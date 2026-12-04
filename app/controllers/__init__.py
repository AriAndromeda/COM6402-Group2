"""Re-export all blueprint controllers."""

from app.controllers.captcha_bp import bp as captcha_bp
from app.controllers.duplicates_bp import bp as duplicates_bp
from app.controllers.docs_bp import bp as docs_bp
from app.controllers.docs_bp import swagger_ui_bp
from app.controllers.requests_bp import bp as requests_bp
from app.controllers.centres_bp import bp as centres_bp
from app.controllers.bookings_bp import bp as bookings_bp
from app.controllers.supervisor_bp import bp as supervisor_bp
from app.controllers.llm_bp import bp as llm_bp

__all__ = [
    "requests_bp",
    "centres_bp",
    "bookings_bp",
    "duplicates_bp",
    "captcha_bp",
    "docs_bp",
    "swagger_ui_bp",
    "supervisor_bp",
    "llm_bp",
]
