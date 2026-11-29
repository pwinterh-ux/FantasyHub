from flask import Blueprint

performance_bp = Blueprint("performance", __name__, url_prefix="/performance")

from . import routes
