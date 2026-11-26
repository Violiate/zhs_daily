"""通知：Server酱 / PushPlus / Bark / 钉钉 / 企业微信 / 飞书 / Telegram / 本地响铃。

原项目只有 pushplus 和 bark，且用 GET 拼 URL（中文和特殊字符容易炸）。
这里统一 POST + JSON，并支持 Cookie 失效主动推送告警。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import sys
import time
from datetime import datetime
from typing import Any, Dict, Optional
from urllib.parse import quote_plus, urlencode, urlparse, urlunparse

import requests
from loguru import logger

from .config import NotifyConfig

_SC3_RE = re.compile(r"^sctp(\d+)t", re.IGNORECASE)


class Notifier:
    def __init__(self, cfg: Optional[NotifyConfig] = None,
                 proxies: Optional[Dict[str, str]] = None):
        self.cfg = cfg or NotifyConfig()
        self.proxies = dict(proxies or {})

    def has_remote_channel(self) -> bool:
        c = self.cfg
        return bool(
            c.serverchan_key
            or c.pushplus_token
            or c.bark_url
            or c.dingtalk_webhook
            or c.wecom_webhook
            or c.feishu_webhook
            or (c.telegram_bot_token and c.telegram_chat_id)
        )

    def send(self, title: str, body: str = "") -> bool:
        logger.info(f"[通知] {title}" + (f" | {body}" if body else ""))
        if not self.cfg.enabled:
            return False

        sent = False
        text = f"{title}\n{body}".strip()

        if self.cfg.serverchan_key:
            url = self._serverchan_url(self.cfg.serverchan_key.strip())
            sent = self._post(
                url,
                channel="Server酱",
                data={"title": title[:100], "desp": body[:4000]},
            ) or sent

        if self.cfg.pushplus_token:
            sent = self._post(
                "https://www.pushplus.plus/send",
                channel="PushPlus",
                json={
                    "token": self.cfg.pushplus_token.strip(),
                    "title": title[:100],
                    "content": body or title,
                    "template": "txt",
                },
            ) or sent

        if self.cfg.bark_url:
            url, payload = self._bark_request(self.cfg.bark_url.strip(), title, body)
            sent = self._post(url, channel="Bark", json=payload) or sent

        if self.cfg.dingtalk_webhook:
            url = self._dingtalk_url(
                self.cfg.dingtalk_webhook.strip(),
                self.cfg.dingtalk_secret.strip(),
            )
            sent = self._post(
                url,
                channel="钉钉",
                json={"msgtype": "text", "text": {"content": text}},
            ) or sent

        if self.cfg.wecom_webhook:
            sent = self._post(
                self.cfg.wecom_webhook.strip(),
                channel="企业微信",
                json={"msgtype": "text", "text": {"content": text}},
            ) or sent

        if self.cfg.feishu_webhook:
            sent = self._post(
                self.cfg.feishu_webhook.strip(),
                channel="飞书",
                json={"msg_type": "text", "content": {"text": text}},
            ) or sent

        if self.cfg.telegram_bot_token and self.cfg.telegram_chat_id:
            sent = self._post(
                f"https://api.telegram.org/bot{self.cfg.telegram_bot_token.strip()}/sendMessage",
                channel="Telegram",
                json={"chat_id": str(self.cfg.telegram_chat_id).strip(), "text": text},
            ) or sent

        if self.cfg.local_beep:
            beep()
        return sent

    def notify_cookie_expired(self, reason: str = "") -> bool:
        """当检测到登录态（Cookie）失效时，向用户发送重新登录推送提醒。"""
        if not self.cfg.enabled or not getattr(self.cfg, "on_cookie_expired", True):
            return False
        detail = (reason or "登录凭证已过期或被服务端拒绝").strip()
        now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        title = "【zhsgo】智慧树 Cookie 已失效，请重新扫码登录"
        body = (
            f"检测时间：{now_str}\n"
            f"失效原因：{detail}\n"
            f"处理方式：请运行 `python daily.py --login`（或双击 `run_login.bat`）重新扫码登录。"
        )
        if not self.has_remote_channel():
            logger.warning(
                "Cookie 已失效，但尚未配置远程推送渠道（可在 config.yaml 的 notify 段配置 "
                "serverchan_key / pushplus_token / bark_url / dingtalk_webhook / "
                "wecom_webhook / feishu_webhook / telegram_*）"
            )
        return self.send(title, body)

    # ---------------------------------------------------------------- 渠道适配

    @staticmethod
    def _serverchan_url(key: str) -> str:
        m = _SC3_RE.match(key)
        if m:
            uid = m.group(1)
            return f"https://{uid}.push.ft07.com/send/{key}.send"
        return f"https://sctapi.ftqq.com/{key}.send"

    @staticmethod
    def _dingtalk_url(webhook: str, secret: str) -> str:
        if not secret:
            return webhook
        ts = str(round(time.time() * 1000))
        to_sign = f"{ts}\n{secret}".encode("utf-8")
        digest = hmac.new(secret.encode("utf-8"), to_sign, digestmod=hashlib.sha256).digest()
        sign = quote_plus(base64.b64encode(digest))
        sep = "&" if "?" in webhook else "?"
        return f"{webhook}{sep}timestamp={ts}&sign={sign}"

    @staticmethod
    def _bark_request(bark_url: str, title: str, body: str) -> tuple[str, Dict[str, Any]]:
        raw = bark_url.rstrip("/")
        if not raw.startswith(("http://", "https://")):
            return "https://api.day.app/push", {
                "device_key": raw,
                "title": title[:100],
                "body": body or title,
            }
        parsed = urlparse(raw)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 1 and parts[0].lower() != "push":
            push_url = urlunparse((parsed.scheme, parsed.netloc, "/push", "", "", ""))
            return push_url, {
                "device_key": parts[0],
                "title": title[:100],
                "body": body or title,
            }
        return raw, {"title": title[:100], "body": body or title}

    def _post(self, url: str, *, channel: str = "通知", **kw: Any) -> bool:
        attempts = [self.proxies] if self.proxies else [None]
        if self.proxies:
            attempts.append(None)
        last_err: Optional[Exception] = None
        for px in attempts:
            try:
                r = requests.post(url, timeout=10, proxies=px, **kw)
                if r.status_code >= 400:
                    logger.warning(f"{channel}推送失败 (HTTP {r.status_code}): {r.text[:200]}")
                    return False
                return self._check_response(channel, r)
            except Exception as e:
                last_err = e
        logger.warning(f"{channel}推送发送失败: {last_err}")
        return False

    @staticmethod
    def _check_response(channel: str, resp: requests.Response) -> bool:
        try:
            data = resp.json()
        except Exception:
            return True
        if not isinstance(data, dict):
            return True
        if "errcode" in data and data.get("errcode") not in (0, "0", None):
            logger.warning(f"{channel}推送返回错误: {data}")
            return False
        if "StatusCode" in data and data.get("StatusCode") not in (0, "0", None):
            logger.warning(f"{channel}推送返回错误: {data}")
            return False
        if channel == "Telegram" and data.get("ok") is False:
            logger.warning(f"{channel}推送返回错误: {data}")
            return False
        if channel in ("PushPlus", "Bark") and data.get("code") not in (200, 0, "200", "0", None):
            logger.warning(f"{channel}推送返回错误: {data}")
            return False
        if channel in ("Server酱", "飞书") and data.get("code") not in (0, "0", 200, None):
            logger.warning(f"{channel}推送返回错误: {data}")
            return False
        return True


def beep(freq: int = 900, duration: int = 280, times: int = 3) -> None:
    try:
        if sys.platform == "win32":
            import winsound
            for _ in range(times):
                winsound.Beep(freq, duration)
        else:
            print("\a" * times, end="", flush=True)
    except Exception:
        pass
