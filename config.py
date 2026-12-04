# config.py
import os

OWNER_ID = 1780243553
API_BASE = "https://api.staticgram.top/bot{token}/{method}"

EMOJI = {
    "crown":   "6457838010503707313",
    "gem":     "2469185257880633226",
    "warn":    "7988224105964943111",
    "cross":   "924015707777565784",
    "allow":   "2206286357721184282",
    "star":    "8489169414519194596",
    "gear":    "2041567378908769052",
    "bell":    "913806720191812092",
    "question": "5317370722882554005",
    "gift":    "7014661585235654655",
    "admin":   "7081390197753348488",
}

# ID кастомных эмодзи из TGP (используются для отправки стикеров).
SUB_EXPIRY_STICKER = "2118692959094759703"
FREEZE_STICKER = "990802966429491733"  # ❄️ — заморозка подписки (TGP)
UNFREEZE_STICKER = "5807654210715522568"  # ☀️ — разморозка подписки (TGP)
# file_id тех же стикеров из StaticGram API (getCustomEmojiStickers) — для sendSticker.
FREEZE_STICKER_FILE_ID = "ZG9jOjk5MDgwMjk2NjQyOTQ5MTczMw"
UNFREEZE_STICKER_FILE_ID = "ZG9jOjU4MDc2NTQyMTA3MTU1MjI1Njg"
WASSUP_STICKER = "3367605608968383893"  # 👻 — стикер на wassup
FROZEN_EMOJI_ID = "3518459743959130037"  # ❄️ — заморозка подписок
MY_EVENTS_STICKER = "3518459743959130037"  # стикер кнопки «Мои ивенты»
ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
WASSUP_STICKER_PATH = os.path.join(ASSETS_DIR, "wassup.tgs")
FREEZE_STICKER_PATH = os.path.join(ASSETS_DIR, "snowflake.tgs")
UNFREEZE_STICKER_PATH = os.path.join(ASSETS_DIR, "unfreeze.tgs")
SUB_EXPIRY_STICKER_PATH = os.path.join(ASSETS_DIR, "sub_expiry.tgs")

THRESHOLDS = [240, 180, 120, 60, 30, 5, 4, 3, 2, 1]

TIME_BUTTONS = [
    ("5 мин",   300),
    ("10 мин",  600),
    ("30 мин",  1800),
    ("60 мин",  3600),
    ("120 мин", 7200),
    ("180 мин", 10800),
]