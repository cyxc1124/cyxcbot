"""空库必须能在当前 Alembic 上从 base 升到 head。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

_MIGRATIONS = Path(__file__).resolve().parents[1] / "shared" / "db" / "migrations"

_ENV_PY = """
from alembic import context
from sqlalchemy import engine_from_config, pool


def run_migrations_online():
    connectable = engine_from_config(
        context.config.get_section(context.config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, render_as_batch=True)
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()
"""


def _config(tmp_path: Path) -> tuple[Config, Path]:
    script_dir = tmp_path / "alembic"
    script_dir.mkdir()
    (script_dir / "env.py").write_text(_ENV_PY, encoding="utf-8")
    db_path = tmp_path / "cyxcbot.db"

    cfg = Config()
    cfg.set_main_option("script_location", str(script_dir))
    cfg.set_main_option("version_locations", str(_MIGRATIONS))
    cfg.set_main_option("version_path_separator", "os")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg, db_path


def test_sqlite_upgrades_from_empty_to_head(tmp_path: Path) -> None:
    cfg, db_path = _config(tmp_path)

    command.upgrade(cfg, "head")

    head = ScriptDirectory.from_config(cfg).get_current_head()
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            version = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            inspector = inspect(conn)
            dynamic_cols = {
                col["name"] for col in inspector.get_columns("shared_db_dynamictarget")
            }
            live_cols = {
                col["name"] for col in inspector.get_columns("shared_db_livetarget")
            }
            tables = set(inspector.get_table_names())
            cache_ddl = conn.execute(
                text(
                    "SELECT sql FROM sqlite_master WHERE name = 'shared_db_aiimagecache'"
                )
            ).scalar_one()
    finally:
        engine.dispose()

    assert version == head
    assert "at_all" in dynamic_cols
    assert "at_all" in live_cols
    assert "shared_db_aiimagecache" in tables
    assert "AUTOINCREMENT" in cache_ddl
    for push_table in (
        "shared_db_pushplantarget",
        "shared_db_pushchannelstate",
        "shared_db_pushbatch",
        "shared_db_pushqueueitem",
        "shared_db_pushqueuetarget",
        "shared_db_pushdeliveryrecord",
        "shared_db_pushdispatchjob",
        "shared_db_pushattempt",
        "shared_db_pushdecision",
    ):
        assert push_table in tables


def _settings_after_proxy_migration(tmp_path: Path, rows: dict[str, str]) -> dict:
    cfg, db_path = _config(tmp_path)
    command.upgrade(cfg, "b8c9d0e1f2g3")
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            for key, value in rows.items():
                conn.execute(
                    text(
                        "INSERT INTO shared_db_systemsetting (key, value, updated_at) "
                        "VALUES (:key, :value, CURRENT_TIMESTAMP)"
                    ),
                    {"key": key, "value": value},
                )
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            return dict(
                conn.execute(
                    text("SELECT key, value FROM shared_db_systemsetting")
                ).all()
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_x_proxy_moves_into_shared_proxies(tmp_path: Path, enabled: str) -> None:
    from shared.config.proxies import load_proxies
    from shared.security.crypto import encrypt_value

    cipher = encrypt_value("p@ss")
    settings = _settings_after_proxy_migration(
        tmp_path,
        {
            "x_proxy_enabled": enabled,
            "x_proxy_scheme": "socks5",
            "x_proxy_host": " proxy.test ",
            "x_proxy_port": "1080",
            "x_proxy_username": "user",
            "x_proxy_password_encrypted": cipher,
        },
    )
    (proxy,) = load_proxies(settings["proxies"])
    assert (proxy.id, proxy.name, proxy.scheme, proxy.host, proxy.port) == (
        "legacy-x",
        "原 X 代理",
        "socks5",
        "proxy.test",
        1080,
    )
    assert (proxy.username, proxy.password) == ("user", "p@ss")
    # 原来启用时 X 与 OpenAI 检测继续走代理，关闭时只保留代理供以后选用。
    selected = "legacy-x" if enabled == "true" else ""
    assert settings["x_proxy_id"] == settings["ai_image_openai_proxy_id"] == selected
    assert settings["x_proxy_host"] == " proxy.test "


def test_proxy_migration_without_legacy_proxy_or_with_new_settings(
    tmp_path: Path,
) -> None:
    settings = _settings_after_proxy_migration(
        tmp_path,
        {
            "x_proxy_enabled": "true",
            "x_proxy_host": "",
            "x_proxy_id": "kept",
        },
    )
    assert json.loads(settings["proxies"]) == []
    assert settings["x_proxy_id"] == "kept"
    assert settings["ai_image_openai_proxy_id"] == ""


def test_push_queue_migration_preserves_existing_monitor_states(tmp_path: Path) -> None:
    cfg, db_path = _config(tmp_path)
    command.upgrade(cfg, "e1f2g3h4i5j6")
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO shared_db_dynamicmonitorstate "
                    "(uid, last_dynamic_id, initialized, pinned_dynamic_id, pending_deliveries, updated_at) "
                    "VALUES ('100', 555, 1, 550, '[{\"dynamic_id\": 556}]', CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO shared_db_livemonitorstate "
                    "(room_id, previous_status, start_time, streamer_name, pending_notifications, updated_at) "
                    "VALUES ('200', 'LIVE', 1700000000, '主播', '{\"pending_start\": true}', CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO shared_db_xmonitorstate "
                    "(username, last_tweet_id, initialized, pending_tweet_id, pending_group_ids, pending_user_ids, updated_at) "
                    "VALUES ('alice', '900', 1, '901#fp', '10001@done,10002@1', '', CURRENT_TIMESTAMP)"
                )
            )
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            assert conn.execute(
                text(
                    "SELECT uid, last_dynamic_id, pending_deliveries FROM shared_db_dynamicmonitorstate"
                )
            ).one() == ("100", 555, '[{"dynamic_id": 556}]')
            assert conn.execute(
                text(
                    "SELECT room_id, previous_status, pending_notifications FROM shared_db_livemonitorstate"
                )
            ).one() == ("200", "LIVE", '{"pending_start": true}')
            assert conn.execute(
                text(
                    "SELECT username, pending_tweet_id, pending_group_ids FROM shared_db_xmonitorstate"
                )
            ).one() == ("alice", "901#fp", "10001@done,10002@1")
    finally:
        engine.dispose()


def test_push_subscription_upgrade_preserves_existing_targets_and_pin(tmp_path: Path):
    from shared.db.alembic_repair import _InspectorProbe, infer_alembic_revision

    cfg, path = _config(tmp_path)
    command.upgrade(cfg, "81bb625ba103")
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as db:
            db.exec_driver_sql(
                "INSERT INTO shared_db_dynamictarget (id,uid,enabled,at_all,created_at,updated_at) VALUES (1,'100',1,0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP),(2,'200',0,0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_dynamictargetgroup(dynamic_target_id,group_id) VALUES (1,'A'),(2,'B')"
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_dynamicmonitorstate (uid,last_dynamic_id,initialized,pinned_dynamic_id,pending_deliveries,updated_at) VALUES ('100', 5, 1, 4, '[]', CURRENT_TIMESTAMP)"
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushqueueitem (id,dedupe_key,platform,source_plugin,event_type,source_key,event_id,status,summary,payload_json,observed_at,enqueue_reason,created_at,updated_at) VALUES (3,'bilibili:dynamic:100:5','bilibili','dynamic_monitor','dynamic','100','5','pending','test','{}',CURRENT_TIMESTAMP,'offline_backlog',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushqueuetarget (item_id,channel,target_type,target_id,status,part_progress,total_parts,updated_at) VALUES (3,'official_qq','group','A','pending',1,2,CURRENT_TIMESTAMP)"
            )
        for _ in range(2):
            command.upgrade(cfg, "head")
            with engine.connect() as db:
                scopes = dict(
                    db.exec_driver_sql(
                        "SELECT source_key,members FROM shared_db_pushsubscriptionstate"
                    ).all()
                )
                assert {k: json.loads(v) for k, v in scopes.items()} == {
                    "100": {"group:A": ""},
                    "200": {},
                }
                assert (
                    infer_alembic_revision(_InspectorProbe(inspect(db)))
                    == ScriptDirectory.from_config(cfg).get_current_head()
                )
                assert db.exec_driver_sql(
                    "SELECT part_progress,subscription_id FROM shared_db_pushqueuetarget"
                ).one() == (1, "")
                assert db.exec_driver_sql(
                    "SELECT pinned_dynamic_id,pinned_queue_item_id FROM shared_db_dynamicmonitorstate"
                ).one() == (4, None)
                assert (
                    db.exec_driver_sql(
                        "SELECT count(*) FROM shared_db_xtimelinecapture"
                    ).scalar()
                    == 0
                )
        command.downgrade(cfg, "81bb625ba103")
        with engine.connect() as db:
            assert (
                infer_alembic_revision(_InspectorProbe(inspect(db))) == "81bb625ba103"
            )
            assert (
                db.exec_driver_sql(
                    "SELECT part_progress FROM shared_db_pushqueuetarget"
                ).scalar()
                == 1
            )
    finally:
        engine.dispose()


def test_delivery_boundary_migration_normalizes_active_aliases(tmp_path):
    cfg, path = _config(tmp_path)
    command.upgrade(cfg, "ce792d32b461")
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as db:
            db.execute(
                text(
                    "INSERT INTO shared_db_pushsubscriptionstate(source_plugin,source_key,members) VALUES ('dynamic_monitor','100',:members)"
                ),
                dict(members=json.dumps({"group:00123": "id", "user:ABC": "other"})),
            )
            for i in [1, 2]:
                db.execute(
                    text(
                        "INSERT INTO shared_db_pushqueueitem (id,dedupe_key,platform,source_plugin,event_type,source_key,event_id,status,summary,payload_json,observed_at,enqueue_reason,created_at,updated_at) VALUES (:i,:key,'bilibili','dynamic_monitor','dynamic','100',:key,'pending','test','{}',CURRENT_TIMESTAMP,'offline_backlog',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
                    ),
                    dict(i=i, key=str(i)),
                )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushqueuetarget (item_id,channel,target_type,target_id,status,part_progress,total_parts,updated_at) VALUES (1,'onebot','group','00123','pending',0,1,CURRENT_TIMESTAMP),(2,'onebot','group','00123','sent',1,1,CURRENT_TIMESTAMP),(2,'onebot','group','123','pending',0,1,CURRENT_TIMESTAMP)"
            )
        command.upgrade(cfg, "head")
        command.upgrade(cfg, "head")
        with engine.connect() as db:
            assert json.loads(
                db.exec_driver_sql(
                    "SELECT members FROM shared_db_pushsubscriptionstate"
                ).scalar_one()
            ) == {"group:123": "id", "user:ABC": "other"}
            assert db.exec_driver_sql(
                "SELECT item_id,target_id FROM shared_db_pushqueuetarget WHERE status='pending'"
            ).all() == [(1, "123")]
            assert (
                db.exec_driver_sql(
                    "SELECT status FROM shared_db_pushqueueitem WHERE id=2"
                ).scalar_one()
                == "completed"
            )
            assert (
                db.exec_driver_sql(
                    "SELECT COUNT(*) FROM shared_db_pushtargetclock"
                ).scalar_one()
                == 0
            )
            assert db.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    finally:
        engine.dispose()


def test_platform_upgrade_preserves_live_active_receipts_and_continuous_dates(tmp_path):
    cfg, path = _config(tmp_path)
    command.upgrade(cfg, "f72a8c04db19")
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as db:
            db.exec_driver_sql(
                "INSERT INTO shared_db_livetarget (id,room_id,enabled,at_all,created_at,updated_at) VALUES (1,'0777',1,0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP),(2,'777',1,0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
            for number, starts in (
                ("777", {"group:1002": "2026-06-01T13:00:00+00:00"}),
                (
                    "0777",
                    {
                        "group:1001": "2026-06-01T18:00:00+00:00",
                        "group:1002": "2026-06-01T18:00:00+00:00",
                    },
                ),
            ):
                db.execute(
                    text(
                        "INSERT INTO shared_db_pushsubscriptionstate(source_plugin,source_key,members,joined_at) VALUES ('live_monitor',:source,:members,:starts)"
                    ),
                    dict(
                        source=number,
                        members=json.dumps(
                            {"group:1001": number + "-A", "group:1002": number + "-B"}
                        ),
                        starts=json.dumps(starts),
                    ),
                )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushqueueitem(id,dedupe_key,platform,source_plugin,event_type,source_key,event_id,status,summary,payload_json,observed_at,enqueue_reason,created_at,updated_at) VALUES (7,'bilibili:live_start:777:777:123','bilibili','live_monitor','live_start','777','777:123','pending','x','{}',CURRENT_TIMESTAMP,'offline',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushqueuetarget(item_id,channel,target_type,target_id,status,updated_at) VALUES (7,'onebot','group','01001','sent',CURRENT_TIMESTAMP),(7,'onebot','group','1001','skipped',CURRENT_TIMESTAMP),(7,'onebot','group','1002','pending',CURRENT_TIMESTAMP)"
            )
            db.execute(
                text(
                    "INSERT INTO shared_db_dynamicmonitorstate(uid,last_dynamic_id,initialized,pin_origins,pending_deliveries,updated_at) VALUES ('88',0,1,:origins,'[]',CURRENT_TIMESTAMP)"
                ),
                dict(origins=json.dumps({"group:01001": ["old", 123]})),
            )
        for _ in range(2):
            command.upgrade(cfg, "head")
            with engine.connect() as db:
                assert db.exec_driver_sql(
                    "SELECT target_id,status FROM shared_db_pushqueuetarget ORDER BY id"
                ).all() == [("1001", "sent"), ("01001", "skipped"), ("1002", "pending")]
                assert json.loads(
                    db.exec_driver_sql(
                        "SELECT pin_origins FROM shared_db_dynamicmonitorstate"
                    ).scalar_one()
                ) == {"group:1001": ["old", 123]}
                for key, members, starts in db.exec_driver_sql(
                    "SELECT source_key,members,joined_at FROM shared_db_pushsubscriptionstate"
                ):
                    assert json.loads(members) == {
                        "group:1001": key + "-A",
                        "group:1002": key + "-B",
                    }
                    assert json.loads(starts) == {
                        "group:1002": "2026-06-01T13:00:00+00:00"
                    }
                assert db.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            command.downgrade(cfg, "f72a8c04db19")
    finally:
        engine.dispose()


@pytest.fixture
def upgraded_dispatch_db(tmp_path: Path):
    cfg, path = _config(tmp_path)
    command.upgrade(cfg, "c8b41d3a070e")
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as db:
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushbatch(id,trigger_mode,created_at,updated_at) "
                "VALUES (5,'auto',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushqueueitem "
                "(id,dedupe_key,platform,source_plugin,event_type,source_key,event_id,"
                "status,current_batch_id,summary,payload_json,observed_at,enqueue_reason,created_at,updated_at) "
                "VALUES (3,'evt','bilibili','dynamic_monitor','dynamic','1','2',"
                "'queued',5,'test','{}',CURRENT_TIMESTAMP,'online',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushqueuetarget "
                "(id,item_id,channel,target_type,target_id,owner_batch_id,in_flight_part,updated_at) "
                "VALUES (7,3,'onebot','group','100',5,1,CURRENT_TIMESTAMP)"
            )
        command.upgrade(cfg, "6cf18ad7e0f9")
        yield cfg, engine
    finally:
        engine.dispose()


def test_dispatch_upgrade_does_not_authorize_legacy_batches(
    upgraded_dispatch_db,
) -> None:
    from shared.db.alembic_repair import (
        _InspectorProbe,
        infer_alembic_revision,
        repair_alembic_version_if_needed,
    )

    cfg, engine = upgraded_dispatch_db
    previous, revision = "c8b41d3a070e", "6cf18ad7e0f9"
    with engine.begin() as db:
        assert not db.exec_driver_sql("SELECT 1 FROM shared_db_pushdispatchjob").first()
        assert not db.exec_driver_sql("SELECT 1 FROM shared_db_pushattempt").first()
        assert not db.exec_driver_sql("SELECT 1 FROM shared_db_pushdecision").first()
        assert db.exec_driver_sql(
            "SELECT id,status FROM shared_db_pushbatch"
        ).one() == (5, "running")
        assert db.exec_driver_sql(
            "SELECT owner_batch_id,in_flight_part FROM shared_db_pushqueuetarget"
        ).one() == (5, 1)
        db.exec_driver_sql("DELETE FROM alembic_version")

    repair_alembic_version_if_needed(str(engine.url))
    with engine.connect() as db:
        assert (
            db.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == revision
        )

    command.downgrade(cfg, previous)
    with engine.connect() as db:
        assert infer_alembic_revision(_InspectorProbe(inspect(db))) == previous
        assert set(inspect(db).get_table_names()).isdisjoint(
            {
                "shared_db_pushdispatchjob",
                "shared_db_pushattempt",
                "shared_db_pushdecision",
            }
        )
        assert db.exec_driver_sql(
            "SELECT owner_batch_id,in_flight_part FROM shared_db_pushqueuetarget"
        ).one() == (5, 1)
    command.upgrade(cfg, revision)
    with engine.connect() as db:
        assert not db.exec_driver_sql("SELECT 1 FROM shared_db_pushdispatchjob").first()


def test_dispatch_constraints_and_retention(upgraded_dispatch_db) -> None:
    _, engine = upgraded_dispatch_db
    with engine.begin() as db:
        db.exec_driver_sql("PRAGMA foreign_keys=ON")
        job = (
            "INSERT INTO shared_db_pushdispatchjob(batch_id,run_id,created_at,updated_at) "
            "VALUES (5,'run',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        db.exec_driver_sql(job)
        assert db.exec_driver_sql(
            "SELECT phase,auto_rate_limit_enabled FROM shared_db_pushdispatchjob"
        ).one() == ("ready", 0)
        with pytest.raises(IntegrityError):
            db.exec_driver_sql(job)
        db.exec_driver_sql(
            "INSERT INTO shared_db_pushattempt "
            "(target_pk,batch_id,part_key,status,created_at,updated_at) "
            "VALUES (7,5,'prefix','sent',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP),"
            "(7,5,'body:0','uncertain',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        decision = (
            "INSERT INTO shared_db_pushdecision(event_key,target_key,decision,created_at) "
            "VALUES ('evt','group:100','ignored',CURRENT_TIMESTAMP)"
        )
        db.exec_driver_sql(decision)
        with pytest.raises(IntegrityError):
            db.exec_driver_sql(decision)
        db.exec_driver_sql("DELETE FROM shared_db_pushbatch WHERE id=5")
        assert not db.exec_driver_sql("SELECT 1 FROM shared_db_pushdispatchjob").first()
        assert (
            db.exec_driver_sql(
                "SELECT count(*) FROM shared_db_pushattempt"
            ).scalar_one()
            == 2
        )
        db.exec_driver_sql("DELETE FROM shared_db_pushqueueitem WHERE id=3")
        assert not db.exec_driver_sql("SELECT 1 FROM shared_db_pushattempt").first()
        assert (
            db.exec_driver_sql(
                "SELECT subscription_id FROM shared_db_pushdecision"
            ).scalar_one()
            == ""
        )
        assert not db.exec_driver_sql("PRAGMA foreign_key_check").first()


def test_dispatch_upgrade_restores_only_proven_live_decisions(tmp_path: Path) -> None:
    cfg, path = _config(tmp_path)
    command.upgrade(cfg, "c8b41d3a070e")
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as db:
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushdeliveryrecord "
                "(trigger_mode,action,outcome,platform,source_plugin,event_type,source_key,"
                "event_id,summary,targets_json,created_at) "
                "VALUES ('manual',?,?,'bilibili','live_monitor',?,'00777',?,'x',"
                """'[{"target_id":"100","status":"sent"}]',CURRENT_TIMESTAMP)""",
                # Replay the same decision across migration pages.
                [("ignore", "ignored", "live_end", "0777:1:2")] * 161
                + [
                    ("ignore", "ignored", "live_end", "777:1:2"),
                    ("ignore", "partial", "live_start", "777:1:2"),
                    ("release", "success", "live_start", "777:2"),
                    ("expire", "ignored", "live_end", "777:3"),
                    ("ignore", "ignored", "pinned", "777:4"),
                ],
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushqueueitem "
                "(id,dedupe_key,platform,source_plugin,event_type,source_key,event_id,"
                "status,summary,payload_json,event_time,observed_at,enqueue_reason,created_at,updated_at) "
                "VALUES (?,?,'bilibili','live_monitor','live_start','0777',?,?,"
                "'x','{}','2026-01-01 00:00:00','2026-01-02 00:00:00','offline',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)",
                [
                    (1, "start", "00777:1:2", "completed"),
                    (2, "end", "777:3", "ignored"),
                    (3, "archived:old", "777:4", "ignored"),
                ],
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushqueuetarget "
                "(item_id,channel,target_type,target_id,status,subscription_id,updated_at) "
                "VALUES (1,'onebot','group',?,?,'former',CURRENT_TIMESTAMP)",
                [("0100", "sent"), ("101", "skipped"), ("102", "uncertain")],
            )
        for _ in range(2):
            command.upgrade(cfg, "head")
            command.upgrade(cfg, "head")
            with engine.connect() as db:
                assert db.exec_driver_sql(
                    "SELECT event_key,target_key,subscription_id,decision "
                    "FROM shared_db_pushdecision ORDER BY event_key,target_key"
                ).all() == [
                    ("bilibili:live_end:00777:777:1:2", "*", "", "ignored"),
                    ("bilibili:live_start:0777:777:1:2", "group:100", "former", "sent"),
                    (
                        "bilibili:live_start:0777:777:1:2",
                        "group:101",
                        "former",
                        "ignored",
                    ),
                    ("bilibili:live_start:0777:777:3", "*", "", "ignored"),
                ]
                assert (
                    db.exec_driver_sql(
                        "SELECT date(created_at) FROM shared_db_pushdecision WHERE decision='sent'"
                    ).scalar_one()
                    == "2026-01-01"
                )
            command.downgrade(cfg, "c8b41d3a070e")
    finally:
        engine.dispose()


def test_dispatch_upgrade_keeps_feed_ignores_separate_from_pin_rounds(
    tmp_path: Path,
) -> None:
    cfg, path = _config(tmp_path)
    command.upgrade(cfg, "c8b41d3a070e")
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as db:
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushdeliveryrecord "
                "(trigger_mode,action,outcome,platform,source_plugin,event_type,source_key,"
                "event_id,summary,targets_json,created_at) "
                "VALUES ('manual','ignore',?,?,?,?,?,?,'x','[]',CURRENT_TIMESTAMP)",
                [
                    ("ignored", "bilibili", "dynamic_monitor", "dynamic", "42", "1"),
                    ("ignored", "bilibili", "dynamic_monitor", "video", "42", "1"),
                    ("ignored", "bilibili", "dynamic_monitor", "video", "42", "2"),
                    ("ignored", "bilibili", "dynamic_monitor", "dynamic", "42", "3"),
                    ("ignored", "x", "x_monitor", "tweet", "name", "1"),
                    ("partial", "x", "x_monitor", "tweet", "name", "2"),
                    ("ignored", "bilibili", "dynamic_monitor", "pinned", "42", "3"),
                ],
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushqueueitem "
                "(dedupe_key,platform,source_plugin,event_type,source_key,event_id,"
                "status,summary,payload_json,event_time,observed_at,enqueue_reason,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,'ignored','x','{}','2026-01-01','2026-01-02',"
                "'offline',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)",
                [
                    ("d", "bilibili", "dynamic_monitor", "dynamic", "42", "4"),
                    ("v", "bilibili", "dynamic_monitor", "video", "42", "5"),
                    ("t", "x", "x_monitor", "tweet", "name", "4"),
                    ("p", "bilibili", "dynamic_monitor", "pinned", "42", "1"),
                    ("archived:5", "bilibili", "dynamic_monitor", "pinned", "42", "2"),
                ],
            )
        command.upgrade(cfg, "head")
        with engine.connect() as db:
            rows = db.exec_driver_sql(
                "SELECT event_key,date(created_at) FROM shared_db_pushdecision "
                "WHERE target_key='*' AND decision='ignored'"
            ).all()
            assert sorted(key for key, _ in rows) == [
                *(f"bilibili:dynamic:42:{event}" for event in range(1, 6)),
                "bilibili:pinned:42:1",
                "x:tweet:name:1",
                "x:tweet:name:4",
            ]
            assert dict(rows)["bilibili:pinned:42:1"] == "2026-01-02"
            assert dict(rows)["bilibili:dynamic:42:4"] == "2026-01-01"
    finally:
        engine.dispose()


def test_deadline_migration_preserves_jobs_and_recovers_empty_revision(
    upgraded_dispatch_db,
):
    from shared.db.alembic_repair import (
        _InspectorProbe,
        infer_alembic_revision,
        repair_alembic_version_if_needed,
    )

    cfg, engine = upgraded_dispatch_db
    with engine.begin() as db:
        db.exec_driver_sql(
            "INSERT INTO shared_db_pushdispatchjob(batch_id,run_id,created_at,updated_at) "
            "VALUES (5,'legacy',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
    for _ in range(2):
        command.upgrade(cfg, "73f05d0a29e4")
        with engine.begin() as db:
            assert db.exec_driver_sql(
                "SELECT run_id, auto_deadline_at FROM shared_db_pushdispatchjob"
            ).one() == ("legacy", None)
            assert (
                infer_alembic_revision(_InspectorProbe(inspect(db))) == "73f05d0a29e4"
            )
            db.exec_driver_sql("DELETE FROM alembic_version")
        repair_alembic_version_if_needed(str(engine.url))
        with engine.connect() as db:
            assert (
                db.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalar_one()
                == "73f05d0a29e4"
            )
        command.downgrade(cfg, "6cf18ad7e0f9")
        with engine.connect() as db:
            assert (
                db.exec_driver_sql(
                    "SELECT run_id FROM shared_db_pushdispatchjob"
                ).scalar_one()
                == "legacy"
            )
            assert (
                infer_alembic_revision(_InspectorProbe(inspect(db))) == "6cf18ad7e0f9"
            )
