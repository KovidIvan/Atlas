from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import settings
import db
from loader import registry
from monitor import _normalize_html
from privacy import scrub_pii
from rules import build_personal_plan


class TestAlgorithmsAndRegistry(unittest.TestCase):
    def test_pii_firewall_masks_all_sensitive_patterns(self) -> None:
        sample = (
            "Студент ivan.petrov@mail.ru, паспорт AB 1234567, "
            "личный номер 3010199A001PB5, ПИНФЛ 30101990012345, "
            "карта 4111 2222 3333 4444, тел. +375 (29) 123-45-67."
        )
        cleaned, hits = scrub_pii(sample)
        self.assertGreaterEqual(hits, 6)
        self.assertIn("[СКРЫТО_EMAIL]", cleaned)
        self.assertIn("[СКРЫТО_ПАСПОРТ]", cleaned)
        self.assertIn("[СКРЫТО_ИДЕНТИФИКАТОР]", cleaned)
        self.assertIn("[СКРЫТО_КАРТА]", cleaned)
        self.assertIn("[СКРЫТО_ТЕЛЕФОН]", cleaned)
        self.assertNotIn("1234567", cleaned)
        self.assertNotIn("ivan.petrov", cleaned)

    def test_module_registry_and_deterministic_plan(self) -> None:
        counts = registry.reload()
        self.assertGreaterEqual(counts["countries"], 2)
        self.assertGreaterEqual(counts["universities"], 1)

        plan_rf = build_personal_plan(
            citizenship="UZ",
            destination="BY",
            university_id="vsu_vitebsk",
            purpose="study",
            housing_type="private",
            entry_via_rf=True,
            arrival_date="2026-09-01",
            completed_map={},
        )
        reg_steps = [s for s in plan_rf.steps if s.id == "registration"]
        self.assertEqual(len(reg_steps), 1)
        self.assertIn("РФ", reg_steps[0].description)

    def test_html_normalization_strips_scripts_and_tags(self) -> None:
        raw_html = "<html><style>.a{}</style><script>var token=123;</script><body><h1>Закон</h1>  <p>Текст</p></body></html>"
        self.assertEqual(_normalize_html(raw_html), "Закон Текст")


async def _exercise_full_db_flow(tc: unittest.TestCase) -> None:
    registry.reload()
    await db.init_db()
    try:
        # Проверка 64-битного Telegram ID (> 2^31 - 1)
        big_tg_id = 6_500_123_456
        await db.delete_user_data(big_tg_id)

        user = await db.upsert_user(
            big_tg_id,
            consent_given=True,
            lang="ru",
            citizenship="uz",
            destination="by",
            university_id="vsu_vitebsk",
            purpose="study",
            housing_type="dorm",
            entry_via_rf=True,
            arrival_date="2026-12-07",
        )
        tc.assertEqual(user["tg_id"], big_tg_id)
        tc.assertTrue(user["consent_given"])
        tc.assertTrue(user["entry_via_rf"])
        tc.assertEqual(user["citizenship"], "UZ")
        tc.assertEqual(user["destination"], "BY")
        tc.assertEqual(user["arrival_date"], "2026-12-07")

        # Чек-лист и напоминания
        await db.toggle_step(big_tg_id, "registration", True)
        progress = await db.get_checklist_progress(big_tg_id)
        tc.assertEqual(progress.get("registration"), True)

        tc.assertFalse(await db.was_reminded(big_tg_id, "med_check"))
        await db.mark_step_reminded(big_tg_id, "med_check")
        tc.assertTrue(await db.was_reminded(big_tg_id, "med_check"))

        # Тикет с автоматической защитой ПД на уровне БД
        ticket_id = await db.create_ticket(
            big_tg_id,
            "vsu_vitebsk",
            "Нужна справка, мой паспорт AB 7654321 и почта student@vsu.by",
        )
        tc.assertGreater(ticket_id, 0)

        my_tickets = await db.list_user_tickets(big_tg_id)
        tc.assertEqual(len(my_tickets), 1)
        tc.assertIn("[СКРЫТО_ПАСПОРТ]", my_tickets[0]["question_scrubbed"])
        tc.assertIn("[СКРЫТО_EMAIL]", my_tickets[0]["question_scrubbed"])

        answered = await db.reply_ticket(ticket_id, "Подойдите в каб. 210 главного корпуса.")
        tc.assertIsNotNone(answered)
        tc.assertEqual(answered["status"], "answered")

        # Обезличенная аналитика и снимки НПА
        await db.log_event("ask", university_id="vsu_vitebsk", country_code="BY", topic="migration")
        test_url = "https://pravo.by/test-coursework-snapshot"
        changed_first = await db.save_nla_snapshot(test_url, "BY", "Тест НПА", "hash_v1", 200)
        changed_same = await db.save_nla_snapshot(test_url, "BY", "Тест НПА", "hash_v1", 200)
        changed_new = await db.save_nla_snapshot(test_url, "BY", "Тест НПА", "hash_v2", 200)
        tc.assertFalse(changed_first)
        tc.assertFalse(changed_same)
        tc.assertTrue(changed_new)

        stats = await db.get_admin_stats()
        tc.assertGreaterEqual(stats["users_count"], 1)
        tc.assertGreaterEqual(stats["total_questions"], 1)

        # Каскадное удаление по Закону РБ № 99-З (ON DELETE CASCADE)
        await db.delete_user_data(big_tg_id)
        tc.assertIsNone(await db.get_user(big_tg_id))
        tc.assertEqual(await db.get_checklist_progress(big_tg_id), {})
        tc.assertEqual(await db.list_user_tickets(big_tg_id), [])
    finally:
        await db.close_db()


class TestSqliteFallback(unittest.IsolatedAsyncioTestCase):
    async def test_sqlite_flow_and_cascade(self) -> None:
        prev_url = settings.database_url
        prev_file = settings.db_file
        with tempfile.TemporaryDirectory() as tmp:
            settings.database_url = ""
            settings.db_file = str(Path(tmp) / "test_atlas.db")
            try:
                await _exercise_full_db_flow(self)
            finally:
                settings.database_url = prev_url
                settings.db_file = prev_file


class TestPostgreSQLBackend(unittest.IsolatedAsyncioTestCase):
    async def test_postgresql_flow_views_and_cascade(self) -> None:
        pg_url = os.environ.get("TEST_DATABASE_URL") or settings.database_url
        if not pg_url.startswith(("postgresql://", "postgres://")):
            self.skipTest("TEST_DATABASE_URL не задан — пропуск интеграционного теста PostgreSQL.")

        prev_url = settings.database_url
        settings.database_url = pg_url
        try:
            await _exercise_full_db_flow(self)
        finally:
            settings.database_url = prev_url

    async def test_fastapi_endpoints_on_postgresql(self) -> None:
        pg_url = os.environ.get("TEST_DATABASE_URL") or settings.database_url
        if not pg_url.startswith(("postgresql://", "postgres://")):
            self.skipTest("TEST_DATABASE_URL не задан — пропуск HTTP-теста на PostgreSQL.")

        import httpx
        from web import app, lifespan

        prev_url = settings.database_url
        settings.database_url = pg_url
        try:
            async with lifespan(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    r_mod = await client.get("/api/modules")
                    self.assertEqual(r_mod.status_code, 200)
                    self.assertEqual(r_mod.json()["privacy"]["database"]["backend"], "postgresql")

                    test_uid = 7_100_200_300
                    r_plan = await client.post(
                        "/api/plan",
                        json={
                            "tg_id": test_uid,
                            "citizenship": "UZ",
                            "destination": "BY",
                            "university_id": "vsu_vitebsk",
                            "purpose": "study",
                            "housing_type": "dorm",
                            "entry_via_rf": False,
                            "arrival_date": "2026-09-01",
                        },
                    )
                    self.assertEqual(r_plan.status_code, 200)

                    r_adm = await client.get(
                        "/api/admin/overview",
                        headers={"X-Admin-Token": settings.admin_token},
                    )
                    self.assertEqual(r_adm.status_code, 200)
                    self.assertEqual(r_adm.json()["stats"]["db_backend"], "postgresql")

                    r_del = await client.delete(f"/api/user/{test_uid}")
                    self.assertEqual(r_del.status_code, 200)
        finally:
            settings.database_url = prev_url


if __name__ == "__main__":
    unittest.main(verbosity=2)
