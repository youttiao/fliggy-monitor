"""Fliggy mtop client — 纯 stdlib + curl，VPS 上零依赖就能跑。

用法：
    from mtop_client import MtopClient
    c = MtopClient(cookies={...})  # cookies 包含 _m_h5_tk / _m_h5_tk_enc / cookie2 / t
    raw = c.shelf(poi_id="1345")
    raw = c.booktips(item_id="...", sku_id="...", poi_id="...")
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from fliggy_selectors import (
    APP_KEY,
    BOOKTIPS_API,
    BOOKTIPS_DEFAULT_DATA,
    BOOKTIPS_VERSION,
    REQUIRED_HEADERS,
    SHELF_API,
    SHELF_DATA_TYPE_SHELF,
    SHELF_FC_GROUP,
    SHELF_FC_NAME,
    SHELF_VERSION,
    TTID,
)

log = logging.getLogger("mtop_client")


class MtopError(Exception):
    pass


# mtop 回「token 过期」时用的 ret 前缀（注意上游拼写 EXOIRED，少了一个 R）。
TOKEN_ERROR_RETS = ("FAIL_SYS_TOKEN_EXOIRED", "FAIL_SYS_TOKEN_EMPTY")


def save_cookies(path: str, cookies: dict[str, str]) -> None:
    """把 cookies 原子写回 cookies.json（格式与读入时一致：{name: value}）。"""
    p = Path(path)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(cookies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(p)


class MtopClient:
    """Fliggy mtop HTTP client. thread-unsafe; create per thread or wrap with lock."""

    CURL_BIN = "/usr/bin/curl"

    def __init__(self, cookies: dict[str, str], timeout: int = 15,
                 cookie_path: str | None = None,
                 on_token_refresh: Callable[[dict[str, str], dict[str, Any]], None] | None = None):
        self.cookies = dict(cookies)
        self.timeout = timeout
        # cookie_path 给了就把刷新出来的 token 写回磁盘，下一轮直接用新的。
        self.cookie_path = cookie_path
        # on_token_refresh 给回调（监控侧记 cookies_history 用）。
        self.on_token_refresh = on_token_refresh
        # 上一次刷新的时间戳：mtop 的 token 有有效期（Set-Cookie Max-Age=5400），
        # 一次刷新就够用一阵子，别每���请求都去刷新一次。
        self._last_refresh_at: float = 0.0
        tk = self.cookies.get("_m_h5_tk", "")
        if "_" not in tk:
            raise MtopError(f"_m_h5_tk format invalid: {tk!r}")
        self._token = tk.split("_", 1)[0]
        self._missing = [k for k in ("_m_h5_tk", "_m_h5_tk_enc", "cookie2", "t") if k not in cookies]
        if self._missing:
            raise MtopError(f"missing required cookies: {self._missing}")

    @staticmethod
    def _sign(token: str, t_ms: str, app_key: str, data_str: str) -> str:
        """MD5(token & t & appKey & data).hexdigest()  ←  raw data 字符串，**不要 sort_keys**"""
        return hashlib.md5(f"{token}&{t_ms}&{app_key}&{data_str}".encode()).hexdigest()

    @staticmethod
    def _parse_set_cookie(head: str) -> dict[str, str]:
        """从响应头里取出所有 Set-Cookie 的「名=值」部分（不含属性）。"""
        out: dict[str, str] = {}
        for line in head.splitlines():
            if not line.lower().startswith("set-cookie:"):
                continue
            first = line.split(":", 1)[1].split(";", 1)[0].strip()
            if "=" in first:
                k, _, v = first.partition("=")
                out[k.strip()] = v.strip()
        return out

    @staticmethod
    def _is_token_error(ret: Any) -> bool:
        if not isinstance(ret, list):
            ret = [ret]
        return any(str(r).startswith(TOKEN_ERROR_RETS) for r in ret)

    def _send(self, url_base: str, data_str: str, token: str,
              cookies: dict[str, str]) -> tuple[str, str, str]:
        """发一次 mtop 请求，返回 (响应头, 响应体, http 状态码)。"""
        t_ms = str(int(time.time() * 1000))
        sig = self._sign(token, t_ms, APP_KEY, data_str)

        url = (f"{url_base}?type=originaljson"
               f"&data={quote(data_str, safe='')}"
               f"&ttid={quote(TTID)}"
               f"&appKey={APP_KEY}"
               f"&t={t_ms}"
               f"&sign={sig}")

        cookie_h = "; ".join(f"{k}={v}" for k, v in cookies.items())
        cmd = [
            self.CURL_BIN, "-sS", "-i",
            "--max-time", str(self.timeout),
            "-H", f"referer: {REQUIRED_HEADERS['referer']}",
            "-H", f"origin:  {REQUIRED_HEADERS['origin']}",
            "-H", f"user-agent: {REQUIRED_HEADERS['user-agent']}",
            "-H", f"cookie: {cookie_h}",
            "-w", "\n%{http_code}",
            url,
        ]
        out = subprocess.check_output(cmd).decode(errors="replace")
        head, sep, rest = out.partition("\r\n\r\n")
        if not sep:
            head, rest = "", out
        body, _, code = rest.rpartition("\n")
        return head, body, code.strip()

    def _refresh_token(self, url_base: str, data_str: str) -> None:
        """向 mtop 要一对新的 sign token（浏览器 H5 页面走的是同一步握手）。

        mtop 的 sign token（_m_h5_tk / _m_h5_tk_enc）有效期不长，过期后接口回
        FAIL_SYS_TOKEN_EXOIRED。带一个「故意过期」的 sign 再发一次请求，mtop 就会
        在 Set-Cookie 里回一对新 token —— 这不是伪造，是上游自己签发的。

        只取 _m_h5_tk / _m_h5_tk_enc：mtop 顺带回的那些「清空会话」的 Set-Cookie
        （unb= / _nk_= / sg= …）只说明**登录态**过期了，把它们写回去会抹掉运营
        手动重新登录拿回来的会话，所以一律丢掉。
        """
        if time.time() - self._last_refresh_at < 60:
            raise MtopError("token refresh throttled (已在一分钟内刷新过)")

        stale = dict(self.cookies)
        stale["_m_h5_tk"] = "0_" + str(int(time.time() * 1000))
        stale.pop("_m_h5_tk_enc", None)

        head, body, _code = self._send(url_base, data_str, "0", stale)
        got = self._parse_set_cookie(head)
        new_tk = got.get("_m_h5_tk")
        new_enc = got.get("_m_h5_tk_enc")
        if not new_tk or not new_enc:
            raise MtopError(
                f"token refresh failed: mtop 没有下发新的 token pair; body[:200]={body[:200]!r}"
            )

        self.cookies["_m_h5_tk"] = new_tk
        self.cookies["_m_h5_tk_enc"] = new_enc
        self._token = new_tk.split("_", 1)[0]
        self._last_refresh_at = time.time()

        if self.cookie_path:
            try:
                save_cookies(self.cookie_path, self.cookies)
            except OSError as e:
                log.warning("刷新后的 cookie 写回 %s 失败: %s", self.cookie_path, e)
        if self.on_token_refresh:
            try:
                self.on_token_refresh(
                    {"_m_h5_tk": new_tk, "_m_h5_tk_enc": new_enc},
                    {"source": "mtop_handshake"},
                )
            except Exception as e:  # 记录失败不该影响抓取
                log.warning("token 刷新回调失败: %s", e)
        log.info("mtop token 已刷新: %s…", new_tk.split("_", 1)[0][:8])

    def _request(self, url_base: str, data_obj: dict[str, Any], version: str) -> dict:
        data_str = json.dumps(data_obj, separators=(",", ":"), ensure_ascii=False)

        for attempt in (0, 1):
            head, body, code = self._send(url_base, data_str, self._token, self.cookies)
            if code != "200":
                raise MtopError(f"HTTP {code}: {body[:500]}")
            try:
                raw = json.loads(body)
            except json.JSONDecodeError as e:
                raise MtopError(f"JSON decode failed: {e}; body[:200]={body[:200]!r}")
            ret = raw.get("ret", [])
            # ret 是 list（可能含 "SUCCESS" 或 "SUCCESS::调用成功" 等），检查任一元素以 SUCCESS 开头
            if ret and any(str(r).startswith("SUCCESS") for r in ret):
                return raw
            if attempt == 0 and self._is_token_error(ret):
                # token 过期 → 重新握手拿新的，再重试一次原请求。
                log.warning("mtop token 过期（%s），刷新后重试", ret)
                self._refresh_token(url_base, data_str)
                continue
            raise MtopError(f"mtop ret != SUCCESS: {ret}; body[:300]={body[:300]!r}")

        raise MtopError("mtop ret != SUCCESS: 重试后仍未成功")

    def shelf(self, poi_id: str) -> dict:
        data = {
            "fcGroup": SHELF_FC_GROUP,
            "fcName": SHELF_FC_NAME,
            "fcData": {
                "dataType": SHELF_DATA_TYPE_SHELF,
                "poiId": str(poi_id),
            },
            "source": "standard_shelf",
            "pageSource": "standard_shelf",
            "h5Version": "1.0.26",
        }
        return self._request(SHELF_API, data, SHELF_VERSION)

    def booktips(self, item_id: str, sku_id: str, poi_id: str) -> dict:
        client_ts = time.strftime("%Y-%m-%d %H:%M:%S.000", time.gmtime())
        data = {
            "itemId": str(item_id),
            "skuId":  str(sku_id),
            "poiId":  str(poi_id),
            **BOOKTIPS_DEFAULT_DATA,
            "userFlowParam": json.dumps(
                {"spmDetail": "", "clientReqTime": client_ts},
                separators=(",", ":"),
            ),
        }
        return self._request(BOOKTIPS_API, data, BOOKTIPS_VERSION)


# ── parse helpers ──────────────────────────────────────────────────
def parse_ticket_cells(shelf_raw: dict) -> list[dict]:
    """从 shelf raw 抽所有「门票」cell + sellerId + 价格/库存。

    Returns: [{itemId, skuId, poiId, poiName, name, price, integerPrice, priceDecimal,
               priceSuffix, sold, cellType, sellerId}, ...]

    price 是给日志/人看的拼接串，**不要**当作精确价格的来源 —— 它由上游 API
    决定是否包含小数（部分接口只回 integerPrice + priceSuffix）。下游做价格
    拆分必须用 integerPrice / priceDecimal / priceSuffix 三个独立字段。
    """
    try:
        shelves = shelf_raw["data"]["result"]["data"]["shelf"]["shelves"]
    except (KeyError, TypeError):
        return []
    out = []
    for shelf in shelves:
        if shelf.get("type") != "ScenicTicketType":
            continue
        cells = list(shelf.get("cells", []))
        for tab in shelf.get("tabs", []):
            cells.extend(tab.get("cells", []))
        for cell in cells:
            if not cell.get("bookingTipsJumpInfo"):
                continue  # 免费票 / 无 tips，跳过
            ps = cell.get("priceStruct", {}) or {}
            out.append({
                "itemId":       str(cell.get("itemId", "")),
                "skuId":        str(cell.get("skuId", "")),
                "poiId":        str(cell.get("poiId", "")),
                "poiName":      str(cell.get("poiName", "")),
                "name":         str(cell.get("name", "")),
                "price":        f"{ps.get('pricePrefix', '¥')}{ps.get('integerPrice', '')}{ps.get('priceSuffix', '')}",
                "integerPrice": str(ps.get("integerPrice", "")),
                "priceDecimal": str(ps.get("decimalPrice", "")),
                "priceSuffix":  str(ps.get("priceSuffix", "")),
                "sold":         str(cell.get("soldStr", "")),
                "cellType":     shelf.get("name", "ScenicTicketType"),
                "sellerId":     str(cell.get("sellerId", "")),
            })
    return out


def parse_seller_info(booktips_raw: dict) -> dict | None:
    """从 booktips raw 抽 sellerName / icon / shopUrl / 服务人数。

    ⚠️ canonical sellerId 是 shelf cell 的（13 位 `2217xxx`），booktips 返回的
    sellerIcon URL 里含另一套 ID（OSS 路径 `6xxx/8xxx`），不要拿来当 sellerId。
    """
    try:
        info = booktips_raw["data"]["sellerInfo"]["data"]
    except (KeyError, TypeError):
        return None
    if not info.get("sellerName"):
        return None
    return {
        "sellerName":   info.get("sellerName"),
        "sellerIcon":   info.get("sellerIcon"),
        "icon":         info.get("icon"),
        "shopJumpUrl":  (info.get("jumpInfo") or {}).get("shopJumpUrl"),
        "serviceStats": info.get("sellerPropList", []),
    }