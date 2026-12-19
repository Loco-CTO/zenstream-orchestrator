import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from unittest.mock import patch

from app.database import DatabaseHandler
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError


class DatabaseHandlerTest(unittest.TestCase):
    def test_concurrent_file_reads_use_distinct_connections(self):
        with tempfile.TemporaryDirectory() as directory:
            database = DatabaseHandler(
                "sqlite", {}, str(Path(directory) / "orchestrator.db")
            )
            try:
                database.execute("CREATE TABLE values_table(value INTEGER)")
                database.execute("INSERT INTO values_table VALUES(1)")
                both_checked_out = threading.Barrier(2, timeout=5)

                def read_value():
                    with database.read_session(label="test:per_thread"):
                        connection = database.read_local.connection.connection
                        # Sequential leases may legitimately reuse one pooled
                        # connection. Keep both leases open until both check out.
                        both_checked_out.wait()
                        self.assertEqual(
                            database.read_execute("SELECT value FROM values_table"),
                            [(1,)],
                        )
                        return connection.driver_connection

                with ThreadPoolExecutor(max_workers=2) as pool:
                    jobs = [pool.submit(read_value) for _ in range(2)]
                    try:
                        first, second = (
                            job.result() for job in as_completed(jobs, timeout=10)
                        )
                    finally:
                        both_checked_out.abort()
                    self.assertIsNot(first, second)
                self.assertIsNone(getattr(database.read_local, "connection", None))
                self.assertEqual(database.metrics()["reader_active"], 0)
            finally:
                database.close()

    def test_reader_leases_release_on_success_and_exception(self):
        with tempfile.TemporaryDirectory() as directory:
            database = DatabaseHandler(
                "sqlite", {}, str(Path(directory) / "orchestrator.db")
            )
            try:
                database.execute("CREATE TABLE values_table(value INTEGER)")
                with database.read_session(label="test:success"):
                    self.assertEqual(
                        database.read_execute("SELECT COUNT(*) FROM values_table"),
                        [(0,)],
                    )
                    time.sleep(0.01)
                with (
                    self.assertRaisesRegex(RuntimeError, "expected"),
                    database.read_session(label="test:exception"),
                ):
                    raise RuntimeError("expected")
                metrics = database.metrics()
                self.assertEqual(metrics["reader_active"], 0)
                self.assertEqual(metrics["reader_holders"], [])
                self.assertGreaterEqual(metrics["reader_sessions"], 2)
                self.assertGreaterEqual(metrics["reader_hold_seconds"], 0)
            finally:
                database.close()

    def test_nested_reader_sessions_share_one_lease_and_emit_safe_label(self):
        with tempfile.TemporaryDirectory() as directory:
            database = DatabaseHandler(
                "sqlite", {}, str(Path(directory) / "orchestrator.db")
            )
            try:
                database.execute("CREATE TABLE values_table(value INTEGER)")
                before = database.metrics()["reader_sessions"]
                with database.read_session(label="catalog:items"):
                    inside = database.metrics()
                    self.assertEqual(inside["reader_active"], 1)
                    self.assertEqual(
                        inside["reader_holders"][0]["label"], "catalog:items"
                    )
                    with database.read_session(label="ignored:nested"):
                        self.assertEqual(database.metrics()["reader_active"], 1)
                after = database.metrics()
                self.assertEqual(after["reader_sessions"], before + 1)
                self.assertEqual(after["reader_active"], 0)
            finally:
                database.close()

    def test_reader_hold_and_checkout_timeout_metrics(self):
        with tempfile.TemporaryDirectory() as directory:
            database = DatabaseHandler(
                "sqlite", {}, str(Path(directory) / "orchestrator.db")
            )
            try:
                database.execute("CREATE TABLE values_table(value INTEGER)")
                with (
                    patch("app.database.READER_LONG_HOLD_SECONDS", 0.01),
                    database.read_session(label="library_cleanup:referenced_paths"),
                ):
                    time.sleep(0.02)
                with (
                    patch.object(
                        database.persistence,
                        "read_sessions",
                        side_effect=SQLAlchemyTimeoutError("pool is busy"),
                    ),
                    self.assertRaises(SQLAlchemyTimeoutError),
                ):
                    database.read_execute("SELECT 1")
                metrics = database.metrics()
                self.assertGreaterEqual(metrics["reader_max_hold_seconds"], 0.01)
                self.assertGreaterEqual(metrics["reader_long_holds"], 1)
                self.assertGreaterEqual(metrics["reader_checkout_timeouts"], 1)
                self.assertEqual(metrics["reader_active"], 0)
            finally:
                database.close()

    def test_write_many_prepares_generator_before_acquiring_writer(self):
        database = DatabaseHandler("sqlite", {}, ":memory:")
        database.execute(
            "CREATE TABLE values_table(sequence INTEGER PRIMARY KEY AUTOINCREMENT, value TEXT)"
        )
        preparing = threading.Event()
        prepared = threading.Event()

        def statements():
            preparing.set()
            self.assertTrue(prepared.wait(2))
            yield "INSERT INTO values_table(value) VALUES(?)", ("batch",)

        worker = threading.Thread(target=lambda: database.write_many(statements()))
        worker.start()
        self.assertTrue(preparing.wait(2))
        database.execute("INSERT INTO values_table(value) VALUES(?)", ("immediate",))
        prepared.set()
        worker.join(2)
        try:
            self.assertFalse(worker.is_alive())
            self.assertEqual(
                database.execute("SELECT value FROM values_table ORDER BY sequence"),
                [("immediate",), ("batch",)],
            )
        finally:
            database.close()

    def test_failed_write_rolls_back_and_raises(self):
        database = DatabaseHandler("sqlite", {}, ":memory:")
        database.execute("CREATE TABLE values_table(value TEXT UNIQUE)")
        database.execute("INSERT INTO values_table VALUES('first')")
        try:
            with self.assertRaises(Exception):
                database.execute("INSERT INTO values_table VALUES('first')")
            database.execute("INSERT INTO values_table VALUES('second')")
            self.assertEqual(
                database.execute("SELECT value FROM values_table ORDER BY value"),
                [("first",), ("second",)],
            )
        finally:
            database.close()

    def test_in_memory_read_error_does_not_rollback_concurrent_write(self):
        database = DatabaseHandler("sqlite", {}, ":memory:")
        database.execute("CREATE TABLE values_table(value INTEGER)")
        transaction_started = threading.Event()
        reader_entered = threading.Event()
        release_reader = threading.Event()
        reader_finished = threading.Event()
        writer_errors = []
        reader_errors = []

        def fail_read():
            reader_entered.set()
            release_reader.wait(2)
            raise RuntimeError("expected read failure")

        database.connection.create_function("wait_then_fail", 0, fail_read)

        def writer():
            try:
                with database.transaction() as cursor:
                    cursor.execute("INSERT INTO values_table VALUES(1)")
                    transaction_started.set()
                    if reader_entered.wait(1):
                        release_reader.set()
                        reader_finished.wait(2)
                    else:
                        release_reader.set()
            except Exception as error:
                writer_errors.append(error)

        def reader():
            if not transaction_started.wait(2):
                reader_errors.append(RuntimeError("writer did not start"))
                reader_finished.set()
                return
            try:
                database.read_execute("SELECT wait_then_fail()")
            except Exception as error:
                reader_errors.append(error)
            finally:
                reader_finished.set()

        writer_thread = threading.Thread(target=writer)
        reader_thread = threading.Thread(target=reader)
        writer_thread.start()
        try:
            self.assertTrue(transaction_started.wait(2))
            reader_thread.start()
            writer_thread.join(4)
            reader_thread.join(4)

            self.assertFalse(writer_thread.is_alive())
            self.assertFalse(reader_thread.is_alive())
            self.assertEqual(writer_errors, [])
            self.assertEqual(len(reader_errors), 1)
            self.assertEqual(database.execute("SELECT value FROM values_table"), [(1,)])
        finally:
            release_reader.set()
            writer_thread.join(2)
            reader_thread.join(2)
            database.close()

    def test_nested_writes_and_reads_share_the_outer_transaction(self):
        database = DatabaseHandler("sqlite", {}, ":memory:")
        database.execute("CREATE TABLE values_table(value INTEGER)")
        try:
            with database.transaction():
                database.execute("INSERT INTO values_table VALUES(?)", (1,))
                database.write_many(
                    [
                        ("INSERT INTO values_table VALUES(?)", (2,)),
                        ("INSERT INTO values_table VALUES(?)", (3,)),
                    ]
                )
                self.assertEqual(
                    database.read_execute(
                        "SELECT value FROM values_table ORDER BY value"
                    ),
                    [(1,), (2,), (3,)],
                )
            self.assertEqual(
                database.execute("SELECT COUNT(*) FROM values_table"), [(3,)]
            )
        finally:
            database.close()

    def test_writer_metrics_include_commit_and_hold_time(self):
        database = DatabaseHandler("sqlite", {}, ":memory:")
        try:
            database.execute("CREATE TABLE values_table(value INTEGER)")
            before = database.metrics()
            database.write_many(
                [
                    ("INSERT INTO values_table VALUES(?)", (1,)),
                    ("INSERT INTO values_table VALUES(?)", (2,)),
                ]
            )
            after = database.metrics()
            self.assertGreaterEqual(after["commit_count"] - before["commit_count"], 1)
            self.assertIn("writer_hold_seconds", after)
        finally:
            database.close()

    def test_writer_gate_admits_waiters_in_arrival_order(self):
        database = DatabaseHandler("sqlite", {}, ":memory:")
        try:
            database.execute("CREATE TABLE values_table(value INTEGER)")
            holder_ready = threading.Event()
            release_holder = threading.Event()
            waiting = [threading.Event() for _ in range(4)]
            writer_local = threading.local()
            condition = database.lock._condition
            original_wait = condition.wait

            def observe_wait(timeout=None):
                # A waiter is in the gate's queue once it reaches the wait
                # after taking a ticket, not as soon as the thread starts.
                waiting[writer_local.value].set()
                return original_wait(timeout)

            def holder():
                with database.transaction():
                    holder_ready.set()
                    self.assertTrue(release_holder.wait(10))

            def writer(value):
                writer_local.value = value
                database.execute("INSERT INTO values_table VALUES(?)", (value,))

            with (
                patch.object(condition, "wait", side_effect=observe_wait),
                ThreadPoolExecutor(max_workers=5) as pool,
            ):
                holding = pool.submit(holder)
                writers = []
                try:
                    self.assertTrue(holder_ready.wait(2))
                    for value, queued in enumerate(waiting):
                        writers.append(pool.submit(writer, value))
                        self.assertTrue(queued.wait(2), f"Writer {value} did not queue")
                finally:
                    release_holder.set()
                holding.result(timeout=5)
                for future in writers:
                    future.result(timeout=5)

            # Thread return order is not commit order; read actual inserts.
            self.assertEqual(
                database.execute("SELECT value FROM values_table ORDER BY rowid"),
                [(0,), (1,), (2,), (3,)],
            )
        finally:
            database.close()
