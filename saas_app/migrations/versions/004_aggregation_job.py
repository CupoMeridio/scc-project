"""Vista aggregata: soglia di 5 pazienti, account di test esclusi, job di aggregazione dedicato.

- users.is_test_account marca gli account dello stress test e del paziente dell'SLA monitor:
  le statistiche del centro non li contano.
- Ogni gruppo delle viste aggregate deve contenere almeno MIN_GROUP_PATIENTS pazienti
  distinti; sotto la soglia il gruppo non compare (o il valore è nullo), così il responsabile
  del centro non può risalire al singolo paziente.
- Il refresh passa dal worker (funzione SECURITY DEFINER) al job di aggregazione, con il
  ruolo saas_aggregator che ha solo il privilegio MAINTAIN sulle viste (PostgreSQL 17+):
  le aggiorna senza esserne proprietario e senza leggere le tabelle.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "004_aggregation_job"
down_revision: Union[str, None] = "003_totp"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MIN_GROUP_PATIENTS = 5
VIEWS = ("v_manager_overview", "v_manager_risk_distribution", "v_manager_weekly_interventions")


def _view_sql(pg: bool) -> dict:
    now = "NOW()" if pg else "CURRENT_TIMESTAMP"
    days_30 = "NOW() - INTERVAL '30 days'" if pg else "datetime('now', '-30 days')"
    days_28 = "NOW() - INTERVAL '28 days'" if pg else "datetime('now', '-28 days')"
    now_cmp = "NOW()" if pg else "datetime('now')"
    week = (
        "FLOOR(EXTRACT(EPOCH FROM (NOW() - i.created_at)) / 604800.0)::int"
        if pg else "CAST((julianday('now') - julianday(i.created_at)) / 7 AS INTEGER)"
    )
    flagged = "IS TRUE" if pg else "= 1"
    not_test = "u.is_test_account IS NOT TRUE" if pg else "u.is_test_account = 0"
    real_patients = f"SELECT p.id FROM patients p JOIN users u ON u.id = p.user_id WHERE {not_test}"
    k = MIN_GROUP_PATIENTS
    shown = f"(SELECT COUNT(*) FROM ({real_patients}) rp) >= {k}"

    def guarded(expr: str) -> str:
        return f"CASE WHEN {shown} THEN ({expr}) END"

    meals = f"meals_predictions m WHERE m.patient_id IN ({real_patients})"
    ivs = f"interventions i WHERE i.patient_id IN ({real_patients})"
    overview = f"""
        SELECT
            1 AS singleton,
            (SELECT COUNT(*) FROM ({real_patients}) rp) AS total_patients,
            (SELECT COUNT(*) FROM doctor_profiles) AS total_doctors,
            {guarded(f"SELECT COUNT(*) FROM {meals} AND m.outcome_code <> 'NO_RECENT_DATA'")} AS total_meals_predictions,
            {guarded(f"SELECT COUNT(*) FROM {meals} AND m.doctor_flag {flagged}")} AS total_flagged_events,
            {guarded(f"SELECT COUNT(*) FROM {ivs}")} AS total_interventions,
            {guarded(f"SELECT COUNT(*) FROM {ivs} AND i.cause = 'model_error'")} AS interventions_by_model_error,
            {guarded(f"SELECT COUNT(*) FROM {ivs} AND i.cause = 'patient_behavior'")} AS interventions_by_patient_behavior,
            {guarded(f'''SELECT AVG(ABS(m.forecasted_glucose_mmol - m.actual_glucose_30m_mmol)) FROM {meals}
                 AND m.actual_glucose_30m_mmol IS NOT NULL AND m.forecasted_glucose_mmol IS NOT NULL
                 AND m.outcome_code <> 'NO_RECENT_DATA' ''')} AS avg_prediction_mae_mmol,
            {guarded(f"SELECT COUNT(*) FROM {meals} AND m.outcome_code <> 'NO_RECENT_DATA' AND m.declared_at >= {days_30}")} AS meals_last_30_days,
            {now} AS generated_at
    """
    risk = f"""
        SELECT m.risk_class, COUNT(*) AS cnt
        FROM {meals} AND m.risk_class BETWEEN 1 AND 7 AND m.outcome_code <> 'NO_RECENT_DATA'
        GROUP BY m.risk_class
        HAVING COUNT(DISTINCT m.patient_id) >= {k}
    """
    weekly = f"""
        SELECT
            {week} AS week_idx,
            COUNT(*) AS total_interventions,
            SUM(CASE WHEN i.cause = 'model_error' THEN 1 ELSE 0 END) AS model_error_count,
            SUM(CASE WHEN i.cause = 'patient_behavior' THEN 1 ELSE 0 END) AS patient_behavior_count
        FROM {ivs} AND i.created_at >= {days_28} AND i.created_at <= {now_cmp}
        GROUP BY 1
        HAVING COUNT(DISTINCT i.patient_id) >= {k}
    """
    return {"v_manager_overview": overview, "v_manager_risk_distribution": risk, "v_manager_weekly_interventions": weekly}


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("is_test_account", sa.Boolean(), nullable=False, server_default=sa.false()))

    bind = op.get_bind()
    pg = bind.dialect.name == "postgresql"
    sql = _view_sql(pg)
    if not pg:
        for name in VIEWS:
            op.execute(sa.text(f"DROP VIEW IF EXISTS {name};"))
            op.execute(sa.text(f"CREATE VIEW {name} AS {sql[name]};"))
        return

    op.execute(sa.text("DROP FUNCTION IF EXISTS refresh_manager_views();"))
    for name in VIEWS:
        op.execute(sa.text(f"DROP MATERIALIZED VIEW IF EXISTS {name};"))
        op.execute(sa.text(f"CREATE MATERIALIZED VIEW {name} AS {sql[name]};"))
    # Indici unici: REFRESH ... CONCURRENTLY non blocca le letture del manager.
    op.execute(sa.text("CREATE UNIQUE INDEX ux_v_manager_overview ON v_manager_overview (singleton);"))
    op.execute(sa.text("CREATE UNIQUE INDEX ux_v_manager_risk_distribution ON v_manager_risk_distribution (risk_class);"))
    op.execute(sa.text("CREATE UNIQUE INDEX ux_v_manager_weekly_interventions ON v_manager_weekly_interventions (week_idx);"))
    for name in VIEWS:
        op.execute(sa.text(f"REVOKE ALL ON {name} FROM PUBLIC;"))

    def _grant_if_exists(role_name: str, statements: Sequence[str]) -> None:
        if bind.execute(sa.text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role_name}).first():
            for stmt in statements:
                op.execute(sa.text(stmt))

    views = ", ".join(VIEWS)
    _grant_if_exists("saas_manager", [f"GRANT SELECT ON {views} TO saas_manager;"])
    # Solo manutenzione (REFRESH): nessuna lettura delle viste né delle tabelle operative.
    _grant_if_exists("saas_aggregator", [
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM saas_aggregator;",
        f"GRANT MAINTAIN ON {views} TO saas_aggregator;",
    ])


def downgrade() -> None:
    raise NotImplementedError("Migrazione 004 non reversibile: ripristinare dal backup.")
