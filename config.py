import os
from re import fullmatch

from dotenv import load_dotenv

load_dotenv()

# ---------- ELASTICSEARCH ----------
ES_URL = os.getenv("ES_URL", "http://127.0.0.1:9200")
NEWS_RETENTION_DAYS = 30

# ---------- ПАЙПЛАЙН ----------
REFRESH_INTERVAL_MINUTES = int(os.getenv("REFRESH_INTERVAL_MINUTES", "2"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "").strip() or "admin"
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")

# ---------- ПОЧТА ----------
EMAIL_SENDER = os.getenv("EMAIL_SENDER", "").strip()
EMAIL_PASSWORD = os.getenv("EMAIL_PASSWORD", "")
EMAIL_RECIPIENT = os.getenv("EMAIL_RECIPIENT", "").strip()
SMTP_SERVER = os.getenv("SMTP_SERVER", "smtp.yandex.ru")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))

# ---------- TELEGRAM ----------
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_PROXY = os.getenv("PROXY_URL", "").strip() or os.getenv("TELEGRAM_PROXY", "").strip() or None
TELEGRAM_CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID", "").strip()
TELEGRAM_PUBLISH_ENABLED = os.getenv("TELEGRAM_PUBLISH_ENABLED", "true").strip().lower() == "true"
TELEGRAM_CONFIGURED = TELEGRAM_PUBLISH_ENABLED and bool(
    TELEGRAM_CHANNEL_ID and (TELEGRAM_BOT_TOKEN or os.getenv("TELEGRAM_TOKEN_CONFIGURED") == "true")
)
TELEGRAM_CHANNEL_NAME = os.getenv("TELEGRAM_CHANNEL_NAME", "").strip() or "Новости e-commerce"
TELEGRAM_CHANNEL_USERNAME = os.getenv("TELEGRAM_CHANNEL_USERNAME", "").strip().removeprefix("@") or "hikollegi_lite"
TELEGRAM_CHANNEL_URL = (
    f"https://t.me/{TELEGRAM_CHANNEL_USERNAME}" if fullmatch(r"[a-zA-Z0-9_]{1,32}", TELEGRAM_CHANNEL_USERNAME) else None
)

# ---------- ИСТОЧНИКИ RSS ----------
SOURCES = {
    "Sostav": "https://www.sostav.ru/rss",
    "AdIndex": "https://adindex.ru/news/news.rss",
    # "РБК": "https://rssexport.rbc.ru/rbcnews/news/30/full.rss",
    "Ведомости": "https://www.vedomosti.ru/rss/rubric/business/retail",
    "Коммерсант": "https://www.kommersant.ru/RSS/corp.xml",
    # "Forbes": "https://www.forbes.ru/newrss.xml",
    # "Shoppers": "https://shoppers.media/rss.xml",
    "ТАСС": "https://tass.ru/rss/v2.xml",
    "РИА Новости": "https://ria.ru/export/rss2/archive/index.xml",
    "Известия": "https://iz.ru/xml/rss/news.xml",
    "Retail.ru": "https://www.retail.ru/rss/news/",
    "CNews": "https://www.cnews.ru/inc/rss/news.xml",
    "Яндекс": "https://ir.yandex.ru/press-releases/news.rss",
    "X5": "https://x5.ru/ru/feed/?post_type=news",
    "Data Insight": "https://datainsight.ru/rss.xml",
    "Retailer.ru": "https://retailer.ru/feed/",
    "Российская газета": "https://rg.ru/xml/index.xml",
    "Постмаркетинг": "https://pstmrk.ru/bitrix/rss.php",
    "Т–Ж": "https://t-j.ru/feed/",
    "New Retail": "https://new-retail.ru/rss/index_all.php",
    "E-Pepper": "https://e-pepper.ru/blogs/news.rss",
}

RSS_EXCERPT_SOURCES = {"ТАСС", "Известия", "Постмаркетинг", "Т–Ж", "New Retail", "E-Pepper"}
RSS_STANDARD_HTTP_SOURCES = {"Известия"}

# ---------- ПУБЛИЧНЫЕ НОВОСТНЫЕ РАЗДЕЛЫ ----------
# Шаблон применяется к пути ссылки внутри раздела.
HTML_SOURCES = {
    "Sostav": ("https://www.sostav.ru/", r"^/publication/[^/]+\.html$"),
    "X5": ("https://www.x5.ru/ru/press-center/press-releases/", r"^/ru/news/[^/]+/?$"),
    "Retailer.ru": ("https://retailer.ru/", r"^/(?:[^/]+-){2,}[^/]+/?$"),
    "Российская газета": ("https://rg.ru/", r"^/20\d{2}/\d{2}/\d{2}/[^/]+\.html$"),
    "РБК": ("https://www.rbc.ru/short_news", r"^/[^/]+/\d{2}/\d{2}/20\d{2}/[^/]+/?$"),
    "Forbes": ("https://www.forbes.ru/", r"^/[^/]+/\d{5,}-[^/]+/?$"),
    "Т–Ж": ("https://t-j.ru/news/", r"^/news/[^/]+/?$"),
    "Постмаркетинг": ("https://pstmrk.ru/", r"^/(?:news|articles|posts|post|material)/[^/]+/?$"),
    "Лента": (
        "https://www.lentagroup.ru/ru/media/news-and-press-releases/",
        r"^/ru/media/news-and-press-releases/[^/]+/?$",
    ),
    "Ozon": ("https://corp.ozon.ru/media", r"^/media/(?:news/)?[^/]+/?$"),
    "ВинЛаб": (
        "https://corp.winelab.ru/ru/press-center/news-and-press-releases/",
        r"^/ru/press-center/news-and-press-releases/[^/]+/?$",
    ),
    "Красное & Белое": (
        "https://krasnoeibeloe.ru/press-center/media-publications/",
        r"^/press-center/media-publications/[^/]+/?$",
    ),
    "Т-Банк": ("https://www.tbank.ru/about/news/", r"^/about/news/\d{8}-[^/]+/?$"),
    "Альфа-Банк": ("https://alfabank.ru/news/t/release/", r"^/news/t/release/[^/]+/?$"),
    "Сбер": ("https://www.sberbank.ru/ru/sberpress/all", r"^/(?:retail/)?ru/sberpress/[^/]+/article/?$"),
    "ВТБ": ("https://www.vtb.ru/about/press/", r"^/about/press/(?:press-releases|news)/[^/]+/?$"),
    "Магнит": (
        "https://www.magnit.com/ru/media/press-releases/",
        r"^/ru/media/press-releases/[^/]+/?$",
    ),
    "Metro": ("https://metro-cc.ru/about/press", r"^/about/(?:press|news)/(?:press-releases/)?[^/]+/?$"),
    "New Retail": ("https://new-retail.ru/novosti/", r"^/novosti/[^/]+/[^/]+/?$"),
    "E-Pepper": ("https://e-pepper.ru/blogs/news", r"^/blogs/news/[^/]+/?$"),
    "Авито": ("https://www.avito.ru/company/press", r"^/company/press/(?:news/)?[^/]+/?$"),
    "М.Видео": (
        "https://www.mvideoeldorado.ru/ru/press-center/press-releases",
        r"^/ru/(?:press-centr/press-relizy/detail|press-center/press-releases)/[^/]+/?$",
    ),
}

PLAYWRIGHT_SOURCES = {
    "Forbes",
    "Т–Ж",
    "Лента",
    "ВинЛаб",
    "Т-Банк",
    "Альфа-Банк",
    "Сбер",
    "ВТБ",
    "Магнит",
    "Metro",
    "М.Видео",
}

# ---------- ПУБЛИЧНЫЕ TELEGRAM-КАНАЛЫ ----------
TELEGRAM_INPUT_CHANNELS = {
    "Sostav": "sostav",
    "X5": "x5news",
    "Retailer.ru": "retailer_news",
    "Российская газета": "rgrunews",
    "Shopper’s": "newspotreb",
    "RWB": "rwb_press_service",
    "ВкусВилл": "news_vkusvill",
    "Постмаркетинг": "pstmarketing",
    "New Retail": "NewRetail",
    "E-Pepper": "e_pepper",
    "Авито": "AvitoLive",
    "Ozon": "ozonhq",
    "РБК": "rbc_news",
    "Forbes": "Forbesrussia",
    "Лента": "lenta_group",
    "ВинЛаб": "winelab_ru",
    "Т-Банк": "tbank",
    "Альфа-Банк": "AlfaBank",
    "Сбер": "sberbank",
    "ВТБ": "bankvtb",
    "Metro": "metroccrus",
}

# ---------- ТЕМАТИКА E-COMMERCE ----------
ECOM_TOPIC_KEYWORDS = [
    # Каналы и модели онлайн-торговли
    "e-commerce",
    "ecommerce",
    "ecom",
    "е-ком",
    "электронная коммерция",
    "электронная торговля",
    "интернет-торговля",
    "онлайн-ритейл",
    "онлайн-торговля",
    "онлайн-продажи",
    "онлайн-заказы",
    "онлайн-покупки",
    "интернет-магазин",
    "интернет-магазины",
    "маркетплейс",
    "маркетплейсы",
    "маркетплейсах",
    "торговая онлайн-площадка",
    "социальная коммерция",
    "social commerce",
    "live commerce",
    "quick commerce",
    "q-commerce",
    "e-grocery",
    "онлайн-супермаркет",
    "c2c",
    "d2c",
    "b2b-маркетплейс",
    "дропшиппинг",
    # Площадки и продавцы
    "wildberries",
    "вайлдберриз",
    "вайлдберрис",
    "рвб",
    "ozon",
    "озон",
    "яндекс маркет",
    "мегамаркет",
    "сбермегамаркет",
    "авито",
    "aliexpress",
    "алиэкспресс",
    "lamoda",
    "ламода",
    "купишуз",
    "детский мир онлайн",
    "яндекс лавка",
    "яндекс лавки",
    "яндекс еда",
    "самокат",
    "купер",
    "shopify",
    "amazon",
    "temu",
    "shein",
    "ebay",
    "etsy",
    "селлер",
    "селлеры",
    "селлеров",
    "кабинет продавца",
    "карточка товара",
    "карточки товаров",
    "комиссия маркетплейса",
    "витрина товаров",
    "подписка продавца",
    "ритейл-медиа",
    "ретейл-медиа",
    "retail media",
    "продвижение товаров",
    # Доставка, платежи и сопровождение онлайн-заказов
    "фулфилмент",
    "фулфиллмент",
    "fulfillment",
    "fbo",
    "fbs",
    "dbs",
    "пвз",
    "пункт выдачи заказов",
    "пункты выдачи заказов",
    "постамат",
    "постаматы",
    "даркстор",
    "dark store",
    "darkstore",
    "последняя миля",
    "экспресс-доставка",
    "доставка онлайн-заказов",
    "доставка день в день",
    "возврат онлайн-заказа",
    "интернет-эквайринг",
    "онлайн-эквайринг",
    "оплата частями",
    "bnpl",
    "касса интернет-магазина",
    "трансграничная электронная торговля",
]

# Заголовки в старом пайплайне также проверяются по прежним широким признакам.
KEYWORDS = [
    *ECOM_TOPIC_KEYWORDS,
    "ритейл",
    "retail",
    "e-com",
    "реклам",
    "интернет-торговл",
    "логистик",
    "склад",
    "лента",
    "магнит",
    "пятерочка",
    "перекресток",
    "вкусвилл",
    "м.видео",
    "эльдорадо",
    "fmcg",
    "fashion",
    "курьер",
    "x5",
    "х5",
    "о'кей",
    "wb",
    "rwb",
]

# ---------- НОВЫЙ КОНВЕЙЕР ----------
NEWS_SEARCH_INDEX = os.getenv("NEWS_SEARCH_INDEX", "ecom-keywords-v1")
NEWS_DUPLICATE_SCORE = float(os.getenv("NEWS_DUPLICATE_SCORE", "0.5"))
NEWS_DUPLICATE_MIN_MATCHES = int(os.getenv("NEWS_DUPLICATE_MIN_MATCHES", "2"))
NEWS_CLEANUP_INTERVAL_MINUTES = int(os.getenv("NEWS_CLEANUP_INTERVAL_MINUTES", "60"))

# Стиль полных версий для сайта. off отключает очередь.
NEWS_AUTHOR_STYLE = os.getenv("NEWS_AUTHOR_STYLE", "off")

# Длинные статьи не участвуют в очередях Telegram и email.
LONGREAD_ENABLED = os.getenv("LONGREAD_ENABLED", "true").lower() == "true"
LONGREAD_AUTO_GENERATE = os.getenv("LONGREAD_AUTO_GENERATE", "true").lower() == "true"
LONGREAD_AUTO_PUBLISH = os.getenv("LONGREAD_AUTO_PUBLISH", "true").lower() == "true"
LONGREAD_DAILY_LIMIT = max(0, int(os.getenv("LONGREAD_DAILY_LIMIT", "100")))
LONGREAD_TOP_K = max(0, min(5, int(os.getenv("LONGREAD_RESEARCH_TOP_K", "5"))))
LONGREAD_TOKEN_LIMIT = int(os.getenv("LONGREAD_MAX_TOKENS_PER_JOB", "30000"))
SITE_URL = os.getenv("SITE_URL", "").rstrip("/")

LONGREAD_AUTO_FROM = os.getenv("LONGREAD_AUTO_FROM", "1970-01-01")
LONGREAD_LOCAL_REVIEW = os.getenv("LONGREAD_LOCAL_REVIEW", "false").lower() == "true"
