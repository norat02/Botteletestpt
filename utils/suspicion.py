"""Chấm điểm đáng ngờ cho tài khoản mới vào nhóm, chỉ dựa trên thông tin Telegram đưa sẵn (không gọi thêm API).

Điểm cao KHÔNG bị ban: chỉ áp dụng biện pháp nhẹ (hạn xác minh ngắn, chỉ được gửi ảnh/video) và báo chủ bot,
vì tên lạ không đồng nghĩa với kẻ xấu. Người đáng tin có thể được "tin cậy" bằng một nút bấm.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

HIGH_SCORE = 5
MEDIUM_SCORE = 3

# Ký tự Cyrillic/Hy Lạp hay dùng để giả chữ Latin trong tên mạo danh.
_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "ј": "j", "ѕ": "s",
    "ԁ": "d", "ӏ": "l", "ᴀ": "a", "ο": "o", "α": "a", "ν": "v", "ε": "e", "ι": "i", "κ": "k", "ρ": "p",
    # i, l, 1, | và ! hay bị đánh tráo cho nhau (Adm1n, AdmlN): gộp về cùng một ký tự khi so sánh.
    "0": "o", "1": "i", "l": "i", "|": "i", "!": "i", "3": "e", "5": "s", "@": "a", "$": "s",
})
_LINK = re.compile(r"(https?:|www\.|t\.me|telegram\.me|\.(com|net|org|xyz|vip|top|cc|club|site|shop|ru|me)\b)", re.I)
_SCAM_WORDS = (
    "support", "hotro", "giveaway", "airdrop", "crypto", "forex", "binance", "casino", "kiemtien",
    "dautu", "daututaichinh", "vaytien", "tuyendung", "xxx", "sexy", "gaixinh", "livestream", "nhanqua",
)
_ADMIN_WORDS = ("admin", "moderator", "quantri", "quantrivien", "chunhom", "owner", "official", "boss")
_AUTO_USERNAME = re.compile(r"^[a-z]+_?\d{6,}$", re.I)


@dataclass(slots=True)
class Assessment:
    score: int = 0
    reasons: list[str] = field(default_factory=list)

    @property
    def level(self) -> str:
        if self.score >= HIGH_SCORE:
            return "high"
        return "medium" if self.score >= MEDIUM_SCORE else "none"

    def add(self, points: int, reason: str) -> None:
        self.score += points
        self.reasons.append(reason)


def normalize_name(text: str | None) -> str:
    """Chữ thường, bỏ dấu tiếng Việt, đổi ký tự giả dạng thành chữ Latin, bỏ khoảng trắng và ký hiệu."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text).casefold().replace("đ", "d")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.translate(_CONFUSABLES)
    return re.sub(r"[^a-z0-9]", "", text)


def display_name(user) -> str:
    return " ".join(part for part in (getattr(user, "first_name", None), getattr(user, "last_name", None)) if part)


def _similar(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def assess_user(user, admins: list) -> Assessment:
    """`admins` là danh sách đối tượng có first_name/last_name/username/id của quản trị viên nhóm."""
    result = Assessment()
    shown = display_name(user)
    shown_norm = normalize_name(shown)
    username = getattr(user, "username", None) or ""
    username_norm = normalize_name(username)

    for admin in admins:
        if int(admin.id) == int(user.id) or getattr(admin, "is_bot", False):
            continue
        admin_name = normalize_name(display_name(admin))
        admin_username = normalize_name(getattr(admin, "username", None))
        if len(admin_name) >= 4 and (shown_norm == admin_name or (len(shown_norm) >= 5 and _similar(shown_norm, admin_name) >= 0.88)):
            result.add(5, f"tên giống quản trị viên {display_name(admin)}")
            break
        if len(admin_username) >= 5 and username_norm and (
            username_norm == admin_username or _similar(username_norm, admin_username) >= 0.88
        ):
            result.add(5, f"username giống quản trị viên @{getattr(admin, 'username', '')}")
            break

    haystack = f"{shown} {username}"
    if _LINK.search(haystack):
        result.add(3, "tên hoặc username chứa link")
    hits = [word for word in _SCAM_WORDS if word in shown_norm or word in username_norm]
    if hits:
        result.add(min(3, 2 * len(hits)), f"từ khóa quảng cáo/lừa đảo trong tên ({', '.join(hits[:3])})")
    claims = [word for word in _ADMIN_WORDS if word in shown_norm or word in username_norm]
    if claims:
        result.add(2, f"tên tự nhận là quản trị ({claims[0]})")
    visible = shown.replace(" ", "")
    if len(visible) >= 4 and sum(not ch.isalnum() for ch in visible) / len(visible) > 0.5:
        result.add(1, "tên chủ yếu là ký hiệu hoặc emoji")
    if _AUTO_USERNAME.match(username):
        result.add(1, "username dạng tự sinh")
    return result
