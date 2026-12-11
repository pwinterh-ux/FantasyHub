"""Persistence for the Perkfolio ledger and its issuer evidence."""
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import BigInteger, DECIMAL, Numeric, UniqueConstraint
from sqlalchemy.types import TypeDecorator

from app import db


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ExactNumeric(TypeDecorator):
    """Store decimals natively on MySQL and as scaled integers on SQLite."""

    impl = Numeric
    cache_ok = True

    def __init__(self, precision=16, scale=2):
        self.precision = precision
        self.scale = scale
        super().__init__(precision, scale)

    def load_dialect_impl(self, dialect):
        if dialect.name == "sqlite":
            return dialect.type_descriptor(BigInteger())
        return dialect.type_descriptor(DECIMAL(self.precision, self.scale))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, float):
            raise TypeError("Use Decimal for Perkfolio values")
        value = Decimal(value)
        scaled = value.scaleb(self.scale)
        if not value.is_finite() or scaled != scaled.to_integral_value() or abs(scaled) >= 10 ** self.precision:
            raise ValueError("Value exceeds the Perkfolio decimal precision")
        return int(scaled) if dialect.name == "sqlite" else value

    def process_result_value(self, value, dialect):
        if value is not None and dialect.name == "sqlite":
            return Decimal(value).scaleb(-self.scale)
        return value


class Household(db.Model):
    __tablename__ = "perkfolio_households"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class HouseholdActivityControl(db.Model):
    """Only household administrators may start a new ledger generation."""
    __tablename__ = "perkfolio_household_activity_controls"

    household_id = db.Column(db.ForeignKey(Household.id, ondelete="CASCADE"), primary_key=True)
    administrator_id = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    generation = db.Column(db.Integer, nullable=False, default=0)


class HouseholdUser(db.Model):
    __tablename__ = "perkfolio_household_users"

    household_id = db.Column(db.ForeignKey(Household.id, ondelete="CASCADE"), primary_key=True)
    user_id = db.Column(db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True)
    household = db.relationship(Household)
    user = db.relationship("User")


class HouseholdMember(db.Model):
    __tablename__ = "perkfolio_household_members"
    __table_args__ = (UniqueConstraint("household_id", "name"),)

    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.ForeignKey(Household.id, ondelete="CASCADE"), nullable=False)
    name = db.Column(db.String(100), nullable=False)


class RewardProgram(db.Model):
    __tablename__ = "perkfolio_reward_programs"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(32), nullable=False, unique=True)
    name = db.Column(db.String(100), nullable=False)
    unit = db.Column(db.String(24), nullable=False)


class CardProduct(db.Model):
    __tablename__ = "perkfolio_card_products"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(48), nullable=False, unique=True)
    issuer = db.Column(db.String(50), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    program_id = db.Column(db.ForeignKey(RewardProgram.id), nullable=False)
    program = db.relationship(RewardProgram)


class ProductVersion(db.Model):
    __tablename__ = "perkfolio_product_versions"
    __table_args__ = (UniqueConstraint("product_id", "effective_from"), UniqueConstraint("product_id", "label"))

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.ForeignKey(CardProduct.id), nullable=False)
    label = db.Column(db.String(48), nullable=False)
    effective_from = db.Column(db.Date, nullable=False)
    effective_through = db.Column(db.Date)
    rules = db.relationship("EarningRule", back_populates="version", order_by="EarningRule.id")


class EarningRule(db.Model):
    __tablename__ = "perkfolio_earning_rules"
    __table_args__ = (UniqueConstraint("version_id", "code"),)

    id = db.Column(db.Integer, primary_key=True)
    version_id = db.Column(db.ForeignKey(ProductVersion.id), nullable=False)
    code = db.Column(db.String(48), nullable=False)
    label = db.Column(db.String(100), nullable=False)
    component = db.Column(db.String(24), nullable=False)
    category = db.Column(db.String(40))
    merchant_prefix = db.Column(db.String(80))
    multiplier = db.Column(ExactNumeric(8, 4), nullable=False)
    effective_from = db.Column(db.Date)
    effective_through = db.Column(db.Date)
    source = db.Column(db.String(160), nullable=False)
    version = db.relationship(ProductVersion, back_populates="rules")


class RewardAccount(db.Model):
    __tablename__ = "perkfolio_reward_accounts"

    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.ForeignKey(Household.id, ondelete="CASCADE"), nullable=False, index=True)
    owner_id = db.Column(db.ForeignKey(HouseholdMember.id), nullable=False)
    program_id = db.Column(db.ForeignKey(RewardProgram.id), nullable=False)
    balance = db.Column(ExactNumeric())
    balance_as_of = db.Column(db.Date)
    program = db.relationship(RewardProgram)


class HouseholdCard(db.Model):
    __tablename__ = "perkfolio_household_cards"
    __table_args__ = (UniqueConstraint("household_id", "owner_id", "product_id", "last_four"),)

    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.ForeignKey(Household.id, ondelete="CASCADE"), nullable=False)
    owner_id = db.Column(db.ForeignKey(HouseholdMember.id), nullable=False)
    product_id = db.Column(db.ForeignKey(CardProduct.id), nullable=False)
    reward_account_id = db.Column(db.ForeignKey(RewardAccount.id), nullable=False, unique=True)
    last_four = db.Column(db.String(4), nullable=False)
    opened_on = db.Column(db.Date, nullable=False)
    closing_day = db.Column(db.SmallInteger, nullable=False)
    due_day = db.Column(db.SmallInteger, nullable=False)
    product_started_on = db.Column(db.Date)
    reward_enrolled_on = db.Column(db.Date)
    anniversary_on = db.Column(db.Date)
    fee_posted_on = db.Column(db.Date)
    welcome_offer = db.Column(db.String(255))
    owner = db.relationship(HouseholdMember)
    product = db.relationship(CardProduct)
    reward_account = db.relationship(RewardAccount)


class CardRuleOverride(db.Model):
    __tablename__ = "perkfolio_card_rule_overrides"
    __table_args__ = (UniqueConstraint("card_id", "merchant", "effective_from"),)

    id = db.Column(db.Integer, primary_key=True)
    card_id = db.Column(db.ForeignKey(HouseholdCard.id, ondelete="CASCADE"), nullable=False)
    merchant = db.Column(db.String(255), nullable=False)
    category = db.Column(db.String(40), nullable=False)
    custom_category = db.Column(db.String(80))
    total_multiplier = db.Column(ExactNumeric(8, 4), nullable=False)
    effective_from = db.Column(db.Date, nullable=False)
    effective_through = db.Column(db.Date)


class ImportBatch(db.Model):
    __tablename__ = "perkfolio_import_batches"

    id = db.Column(db.Integer, primary_key=True)
    card_id = db.Column(db.ForeignKey(HouseholdCard.id, ondelete="CASCADE"), nullable=False, index=True)
    uploaded_by = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    filename = db.Column(db.String(160), nullable=False)
    file_hash = db.Column(db.String(64), nullable=False)
    mapping_version = db.Column(db.String(32), nullable=False)
    state = db.Column(db.String(20), nullable=False)
    row_count = db.Column(db.Integer, nullable=False)
    duplicate_count = db.Column(db.Integer, nullable=False, default=0)
    imported_count = db.Column(db.Integer, nullable=False, default=0)
    preview = db.Column(db.JSON(none_as_null=True))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    confirmed_at = db.Column(db.DateTime)


class CardTransaction(db.Model):
    __tablename__ = "perkfolio_transactions"
    __table_args__ = (
        UniqueConstraint("card_id", "fingerprint", "occurrence"),
        db.Index("ix_pf_txn_card_dates", "card_id", "transaction_date", "post_date"),
        db.Index("ix_pf_txn_card_cycle", "card_id", "cycle_close"),
    )

    id = db.Column(db.Integer, primary_key=True)
    card_id = db.Column(db.ForeignKey(HouseholdCard.id, ondelete="CASCADE"), nullable=False)
    batch_id = db.Column(db.ForeignKey(ImportBatch.id), nullable=False)
    source_row = db.Column(db.Integer, nullable=False)
    fingerprint = db.Column(db.String(64), nullable=False)
    occurrence = db.Column(db.Integer, nullable=False)
    transaction_date = db.Column(db.Date, nullable=False)
    post_date = db.Column(db.Date)
    cycle_close = db.Column(db.Date)
    description = db.Column(db.String(255), nullable=False)
    merchant = db.Column(db.String(255), nullable=False)
    issuer_category = db.Column(db.String(100))
    source_type = db.Column(db.String(60))
    kind = db.Column(db.String(24), nullable=False)
    original_amount = db.Column(ExactNumeric(), nullable=False)
    eligible_spend = db.Column(ExactNumeric(), nullable=False)
    pre_open_override = db.Column(db.Boolean, nullable=False, default=False)
    calculation = db.relationship("RewardCalculation", uselist=False, back_populates="transaction",
                                  cascade="all, delete-orphan")
    match = db.relationship("RewardMatch", uselist=False, back_populates="transaction")


class RewardCalculation(db.Model):
    __tablename__ = "perkfolio_reward_calculations"

    id = db.Column(db.Integer, primary_key=True)
    transaction_id = db.Column(db.ForeignKey(CardTransaction.id, ondelete="CASCADE"), unique=True, nullable=False)
    version_id = db.Column(db.ForeignKey(ProductVersion.id))
    program_id = db.Column(db.ForeignKey(RewardProgram.id), nullable=False)
    override_id = db.Column(db.ForeignKey(CardRuleOverride.id))
    category = db.Column(db.String(80), nullable=False)
    classification_source = db.Column(db.String(32), nullable=False)
    confidence = db.Column(db.String(20), nullable=False)
    total = db.Column(ExactNumeric(), nullable=False)
    multiplier = db.Column(ExactNumeric(8, 4), nullable=False)
    calculated_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    recalculated_by = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    transaction = db.relationship(CardTransaction, back_populates="calculation")
    override = db.relationship(CardRuleOverride)
    version = db.relationship(ProductVersion)
    components = db.relationship("RewardComponent", cascade="all, delete-orphan", order_by="RewardComponent.id")


class RewardComponent(db.Model):
    __tablename__ = "perkfolio_reward_components"

    id = db.Column(db.Integer, primary_key=True)
    calculation_id = db.Column(db.ForeignKey(RewardCalculation.id, ondelete="CASCADE"), nullable=False, index=True)
    rule_id = db.Column(db.ForeignKey(EarningRule.id))
    bucket = db.Column(db.String(24), nullable=False)
    label = db.Column(db.String(100), nullable=False)
    multiplier = db.Column(ExactNumeric(8, 4), nullable=False)
    points = db.Column(ExactNumeric(), nullable=False)


class ObservedReward(db.Model):
    __tablename__ = "perkfolio_observed_rewards"
    __table_args__ = (
        UniqueConstraint("card_id", "fingerprint", "occurrence"),
        db.Index("ix_pf_evidence_account_date", "reward_account_id", "activity_date"),
    )

    id = db.Column(db.Integer, primary_key=True)
    card_id = db.Column(db.ForeignKey(HouseholdCard.id, ondelete="CASCADE"), nullable=False)
    reward_account_id = db.Column(db.ForeignKey(RewardAccount.id), nullable=False)
    entered_by = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    fingerprint = db.Column(db.String(64), nullable=False)
    occurrence = db.Column(db.Integer, nullable=False, default=1)
    activity_date = db.Column(db.Date, nullable=False)
    kind = db.Column(db.String(24), nullable=False)
    description = db.Column(db.String(255), nullable=False)
    merchant = db.Column(db.String(255), nullable=False)
    amount = db.Column(ExactNumeric())
    points = db.Column(ExactNumeric(), nullable=False)
    multiplier = db.Column(ExactNumeric(8, 4))
    source = db.Column(db.String(48), nullable=False)
    posting_status = db.Column(db.String(12), nullable=False, default="unknown", server_default="unknown")
    duplicate_review = db.Column(db.String(12), nullable=False, default="none", server_default="none")
    requires_manual_match = db.Column(db.Boolean, nullable=False, default=False)
    withdrawn_at = db.Column(db.DateTime)
    withdrawn_by = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    withdrawal_reason = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    match = db.relationship("RewardMatch", uselist=False, back_populates="evidence")


class RewardMatch(db.Model):
    __tablename__ = "perkfolio_reward_matches"

    id = db.Column(db.Integer, primary_key=True)
    transaction_id = db.Column(db.ForeignKey(CardTransaction.id, ondelete="CASCADE"), unique=True, nullable=False)
    evidence_id = db.Column(db.ForeignKey(ObservedReward.id, ondelete="CASCADE"), unique=True, nullable=False)
    method = db.Column(db.String(32), nullable=False)
    confidence = db.Column(db.String(20), nullable=False)
    date_difference = db.Column(db.Integer, nullable=False)
    post_date_difference = db.Column(db.Integer)
    merchant_equal = db.Column(db.Boolean, nullable=False)
    amount_difference = db.Column(ExactNumeric())
    confirmed_by = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    override_reason = db.Column(db.String(255))
    matched_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    transaction = db.relationship(CardTransaction, back_populates="match")
    evidence = db.relationship(ObservedReward, back_populates="match")


class ReconciliationCycle(db.Model):
    __tablename__ = "perkfolio_reconciliation_cycles"
    __table_args__ = (UniqueConstraint("card_id", "closing_on"),)

    id = db.Column(db.Integer, primary_key=True)
    card_id = db.Column(db.ForeignKey(HouseholdCard.id, ondelete="CASCADE"), nullable=False)
    closing_on = db.Column(db.Date, nullable=False)
    entered_by = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    tolerance = db.Column(ExactNumeric(), nullable=False)
    status = db.Column(db.String(24), nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    buckets = db.relationship("ReconciliationBucket", cascade="all, delete-orphan", order_by="ReconciliationBucket.id")


class ReconciliationBucket(db.Model):
    __tablename__ = "perkfolio_reconciliation_buckets"
    __table_args__ = (UniqueConstraint("cycle_id", "kind"),)

    id = db.Column(db.Integer, primary_key=True)
    cycle_id = db.Column(db.ForeignKey(ReconciliationCycle.id, ondelete="CASCADE"), nullable=False)
    kind = db.Column(db.String(24), nullable=False)
    expected = db.Column(ExactNumeric(), nullable=False)
    observed = db.Column(ExactNumeric())


class ReviewItem(db.Model):
    __tablename__ = "perkfolio_review_items"
    __table_args__ = (UniqueConstraint("card_id", "reference"),)

    id = db.Column(db.Integer, primary_key=True)
    card_id = db.Column(db.ForeignKey(HouseholdCard.id, ondelete="CASCADE"), nullable=False)
    reference = db.Column(db.String(64), nullable=False)
    cause = db.Column(db.String(36), nullable=False)
    detail = db.Column(db.String(255), nullable=False)
    opened_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    resolved_at = db.Column(db.DateTime)


class RewardAccountLink(db.Model):
    """Map an additional card to an issuer account already represented in the household."""

    __tablename__ = "perkfolio_reward_account_links"

    card_id = db.Column(db.ForeignKey(HouseholdCard.id, ondelete="CASCADE"), primary_key=True)
    account_id = db.Column(db.ForeignKey(RewardAccount.id), nullable=False, index=True)
    created_by = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    account = db.relationship(RewardAccount)


class RewardEvidenceDecision(db.Model):
    __tablename__ = "perkfolio_evidence_decisions"

    id = db.Column(db.Integer, primary_key=True)
    evidence_id = db.Column(db.ForeignKey(ObservedReward.id), nullable=False, index=True)
    actor_id = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    before = db.Column(db.JSON, nullable=False)
    after = db.Column(db.JSON, nullable=False)
    notes = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class ConfirmedRewardTransfer(db.Model):
    """An explicit household pairing of two existing issuer observations."""

    __tablename__ = "perkfolio_confirmed_transfers"

    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.ForeignKey(Household.id), nullable=False, index=True)
    outgoing_id = db.Column(db.ForeignKey(ObservedReward.id), nullable=False, unique=True)
    incoming_id = db.Column(db.ForeignKey(ObservedReward.id), nullable=False, unique=True)
    confirmed_by = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    notes = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class RewardBalance(db.Model):
    __tablename__ = "perkfolio_reward_balances"
    __table_args__ = (db.Index("ix_pf_balance_account_scope_date", "account_id", "scope", "observed_on"),)

    id = db.Column(db.Integer, primary_key=True)
    household_id = db.Column(db.ForeignKey(Household.id, ondelete="CASCADE"), nullable=False)
    account_id = db.Column(db.ForeignKey(RewardAccount.id), nullable=False)
    program_id = db.Column(db.ForeignKey(RewardProgram.id), nullable=False)
    unit = db.Column(db.String(24), nullable=False)
    balance = db.Column(ExactNumeric(), nullable=False)
    observed_on = db.Column(db.Date, nullable=False)
    observed_at = db.Column(db.DateTime)
    day_end = db.Column(db.Boolean, nullable=False, default=False)
    scope = db.Column(db.String(16), nullable=False)
    source = db.Column(db.String(32), nullable=False)
    checkpoint = db.Column(db.Boolean, nullable=False, default=False)
    notes = db.Column(db.String(255))
    supersedes_id = db.Column(db.ForeignKey("perkfolio_reward_balances.id"), unique=True)
    created_by = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class RewardActivityCoverage(db.Model):
    __tablename__ = "perkfolio_reward_activity_coverage"
    __table_args__ = (UniqueConstraint("account_id", "starts_on", "ends_on", "scope"),)

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.ForeignKey(RewardAccount.id), nullable=False)
    starts_on = db.Column(db.Date, nullable=False)
    ends_on = db.Column(db.Date, nullable=False)
    scope = db.Column(db.String(16), nullable=False)
    created_by = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    revoked_at = db.Column(db.DateTime)
    revoked_by = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))


class EarningProposal(db.Model):
    __tablename__ = "perkfolio_earning_proposals"
    __table_args__ = (UniqueConstraint("card_id", "issue_key"),)

    id = db.Column(db.Integer, primary_key=True)
    card_id = db.Column(db.ForeignKey(HouseholdCard.id, ondelete="CASCADE"), nullable=False)
    issue_key = db.Column(db.String(64), nullable=False)
    status = db.Column(db.String(16), nullable=False, default="open")
    evidence = db.Column(db.JSON, nullable=False)
    terms = db.Column(db.JSON, nullable=False)
    revision = db.Column(db.Integer, nullable=False, default=1)
    approved_impact = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    decisions = db.relationship("ProposalDecision", order_by="ProposalDecision.id")


class ProposalDecision(db.Model):
    __tablename__ = "perkfolio_proposal_decisions"

    id = db.Column(db.Integer, primary_key=True)
    proposal_id = db.Column(db.ForeignKey(EarningProposal.id), nullable=False, index=True)
    actor_id = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    action = db.Column(db.String(24), nullable=False)
    impact_signature = db.Column(db.String(64))
    notes = db.Column(db.String(255))
    terms = db.Column(db.JSON, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class CardEarningRule(db.Model):
    __tablename__ = "perkfolio_card_earning_rules"

    id = db.Column(db.Integer, primary_key=True)
    proposal_id = db.Column(db.ForeignKey(EarningProposal.id), nullable=False, unique=True)
    card_id = db.Column(db.ForeignKey(HouseholdCard.id), nullable=False, index=True)
    scope = db.Column(db.String(16), nullable=False)
    selector = db.Column(db.String(255), nullable=False)
    mode = db.Column(db.String(12), nullable=False)
    multiplier = db.Column(ExactNumeric(8, 4), nullable=False)
    category = db.Column(db.String(40))
    effective_from = db.Column(db.Date, nullable=False)
    effective_through = db.Column(db.Date, nullable=False)
    disabled_at = db.Column(db.DateTime)


class RewardCalculationAudit(db.Model):
    __tablename__ = "perkfolio_calculation_audits"

    id = db.Column(db.Integer, primary_key=True)
    transaction_id = db.Column(db.ForeignKey(CardTransaction.id, ondelete="CASCADE"), nullable=False, index=True)
    proposal_id = db.Column(db.ForeignKey(EarningProposal.id))
    actor_id = db.Column(db.ForeignKey("users.id", ondelete="SET NULL"))
    action = db.Column(db.String(16), nullable=False)
    before = db.Column(db.JSON, nullable=False)
    after = db.Column(db.JSON, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


TABLES = [table for table in db.metadata.sorted_tables if table.name.startswith("perkfolio_")]
