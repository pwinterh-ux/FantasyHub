"""Household rewards tracking inside RosterDash."""
from flask import Blueprint

perkfolio_bp = Blueprint("perkfolio", __name__, url_prefix="/perkfolio")

from . import routes, accounting_routes, connect_routes  # noqa: E402,F401
