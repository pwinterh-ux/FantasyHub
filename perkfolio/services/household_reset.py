"""Reset a single ledger under the same card locks as its import writers."""
from sqlalchemy import select
from app import db
from models import User
from .. import models as m


def lock_household(household_id):
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))
    return m.Household.query.filter_by(id=household_id).with_for_update().one_or_none()


def generation(household_id):
    control = db.session.get(m.HouseholdActivityControl, household_id)
    return control.generation if control else 0


def may_reset(household_id, actor):
    if not db.session.get(m.HouseholdUser, (household_id, actor.id)):
        return False
    control = db.session.get(m.HouseholdActivityControl, household_id)
    if actor.is_admin or control and control.administrator_id == actor.id:
        return True
    # A legacy household with a single login has an unambiguous administrator.
    return control is None and m.HouseholdUser.query.filter_by(household_id=household_id).count() == 1


def activity_counts(household_id):
    cards = select(m.HouseholdCard.id).where(m.HouseholdCard.household_id == household_id)
    return (m.CardTransaction.query.filter(m.CardTransaction.card_id.in_(cards)).count(),
            m.ObservedReward.query.filter(m.ObservedReward.card_id.in_(cards)).count())


def reset(household_id, actor_id):
    # Caller starts a fresh transaction. Acquire parent, cards, and accounts in order.
    lock_household(household_id)
    actor = db.session.get(User, actor_id)
    if not actor or not may_reset(household_id, actor):
        raise PermissionError
    cards = [c.id for c in m.HouseholdCard.query.filter_by(household_id=household_id)
             .order_by(m.HouseholdCard.id).with_for_update()]
    accounts = [a.id for a in m.RewardAccount.query.filter_by(household_id=household_id)
                .order_by(m.RewardAccount.id).with_for_update()]
    txn = select(m.CardTransaction.id).where(m.CardTransaction.card_id.in_(cards))
    rewards = select(m.ObservedReward.id).where(m.ObservedReward.card_id.in_(cards))
    calculated = select(m.RewardCalculation.id).where(m.RewardCalculation.transaction_id.in_(txn))
    cycles = select(m.ReconciliationCycle.id).where(m.ReconciliationCycle.card_id.in_(cards))

    proposals = m.EarningProposal.query.filter(m.EarningProposal.card_id.in_(cards))
    configured = select(m.CardEarningRule.proposal_id).where(m.CardEarningRule.card_id.in_(cards))
    retained = proposals.filter(db.or_(m.EarningProposal.id.in_(configured), m.EarningProposal.status == "approved"))
    obsolete = proposals.filter(~m.EarningProposal.id.in_(configured), m.EarningProposal.status != "approved")
    retained.update({m.EarningProposal.evidence: {}}, synchronize_session=False)

    def clear(model, condition):
        model.query.filter(condition).delete(synchronize_session=False)

    clear(m.RewardCalculationAudit, m.RewardCalculationAudit.transaction_id.in_(txn))
    clear(m.ProposalDecision, m.ProposalDecision.proposal_id.in_(obsolete.with_entities(m.EarningProposal.id).statement))
    obsolete.delete(synchronize_session=False)
    clear(m.ConfirmedRewardTransfer, m.ConfirmedRewardTransfer.household_id == household_id)
    clear(m.RewardEvidenceDecision, m.RewardEvidenceDecision.evidence_id.in_(rewards))
    clear(m.RewardMatch, m.RewardMatch.transaction_id.in_(txn))
    clear(m.RewardComponent, m.RewardComponent.calculation_id.in_(calculated))
    clear(m.RewardCalculation, m.RewardCalculation.transaction_id.in_(txn))
    clear(m.ReconciliationBucket, m.ReconciliationBucket.cycle_id.in_(cycles))
    for model in (m.ReconciliationCycle, m.ReviewItem, m.ObservedReward, m.CardTransaction, m.ImportBatch):
        clear(model, model.card_id.in_(cards))
    balances = m.RewardBalance.query.filter_by(household_id=household_id)
    balances.update({m.RewardBalance.supersedes_id: None}, synchronize_session=False)
    balances.delete(synchronize_session=False)
    clear(m.RewardActivityCoverage, m.RewardActivityCoverage.account_id.in_(accounts))
    m.RewardAccount.query.filter_by(household_id=household_id).update(
        {m.RewardAccount.balance: None, m.RewardAccount.balance_as_of: None}, synchronize_session=False)
    control = db.session.get(m.HouseholdActivityControl, household_id)
    if control:
        control.generation += 1
    else:
        db.session.add(m.HouseholdActivityControl(household_id=household_id, administrator_id=actor.id, generation=1))
