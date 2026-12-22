import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import subprocess
import time
import weakref

from config import settings

logger = logging.getLogger(__name__)

CORAL_EXECUTOR_MAX_WORKERS = 2
_coral_executor: ThreadPoolExecutor | None = None
_loop_semaphores: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()


def get_coral_executor() -> ThreadPoolExecutor:
    """Return a dedicated bounded ThreadPoolExecutor for blocking Coral subprocesses."""
    global _coral_executor
    if _coral_executor is None:
        _coral_executor = ThreadPoolExecutor(
            max_workers=CORAL_EXECUTOR_MAX_WORKERS,
            thread_name_prefix="nexus-coral",
        )
    return _coral_executor


def _get_loop_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _loop_semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(CORAL_EXECUTOR_MAX_WORKERS)
        _loop_semaphores[loop] = sem
    return sem


def _build_coral_cmd(sql: str, params: dict | None = None) -> list[str]:
    cmd = ["coral", "sql", sql, "--format", "json"]
    if params:
        cmd.extend(["--params", json.dumps(params)])
    return cmd


def coral_query(
    sql: str,
    params: dict | None = None,
) -> list[dict]:
    """Execute Coral SQL query with retry logic and timeout handling.

    Returns empty list [] if Coral is unavailable or times out after retries.
    Raises RuntimeError if query fails permanently.
    """

    # Demo mode -> fixtures
    if settings.DEMO_MODE:

        from coral.mock_client import mock_query

        return mock_query(params or {})

    cmd = _build_coral_cmd(sql, params)

    # Retry logic: 2 attempts with backoff (5s, 10s)
    max_attempts = 2
    backoff_delays = [5, 10]

    for attempt in range(max_attempts):
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
            )

            if result.returncode != 0:
                raise RuntimeError(
                    f"Coral query failed: {result.stderr}"
                )

            return json.loads(
                result.stdout.strip()
            )

        except subprocess.TimeoutExpired as e:
            logger.warning(
                f"Coral query timeout on attempt {attempt + 1}/{max_attempts}: {str(e)}"
            )
            if attempt < max_attempts - 1:
                delay = backoff_delays[attempt]
                logger.info(f"Retrying after {delay}s...")
                time.sleep(delay)
            else:
                # Final timeout: raise to distinguish from valid empty result
                logger.error(
                    "Coral query failed after retries (timeout). "
                    "Source may be unavailable."
                )
                raise RuntimeError(
                    "Coral query timeout after retries. "
                    "The subprocess did not respond within 30 seconds. "
                    "Coral sources may be unavailable or overloaded."
                )

        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse Coral JSON response: {str(e)}")
            raise RuntimeError(f"Coral JSON parse error: {str(e)}")

        except Exception as e:
            logger.error(f"Coral query error on attempt {attempt + 1}: {str(e)}")
            if attempt == max_attempts - 1:
                raise

    return []


async def coral_query_async(
    sql: str,
    params: dict | None = None,
    *,
    timeout: float = 30.0,
    max_attempts: int = 2,
    backoff_delays: tuple[float, ...] = (5.0, 10.0),
) -> list[dict]:
    """Execute Coral SQL via non-blocking async subprocess bounded by a concurrency semaphore.

    Avoids consuming the shared FastAPI/asyncio default thread pool.
    """
    if settings.DEMO_MODE:
        from coral.mock_client import mock_query

        return mock_query(params or {})

    cmd = _build_coral_cmd(sql, params)
    attempts = max(1, int(max_attempts))
    semaphore = _get_loop_semaphore()

    for attempt in range(attempts):
        proc: asyncio.subprocess.Process | None = None
        try:
            async with semaphore:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout_bytes, stderr_bytes = await asyncio.wait_for(
                        proc.communicate(),
                        timeout=timeout,
                    )
                except asyncio.CancelledError:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                    raise
                except asyncio.TimeoutError:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                    raise

            stdout_text = stdout_bytes.decode("utf-8", errors="replace")
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")

            if proc.returncode != 0:
                raise RuntimeError(f"Coral query failed: {stderr_text}")

            return json.loads(stdout_text.strip())

        except asyncio.TimeoutError as exc:
            logger.warning(
                "Coral async query timeout on attempt %s/%s",
                attempt + 1,
                attempts,
            )
            if attempt < attempts - 1:
                delay = (
                    backoff_delays[min(attempt, len(backoff_delays) - 1)]
                    if backoff_delays
                    else 0.0
                )
                if delay > 0:
                    await asyncio.sleep(delay)
            else:
                raise RuntimeError(
                    "Coral query timeout after retries. "
                    f"The subprocess did not respond within {int(timeout)} seconds. "
                    "Coral sources may be unavailable or overloaded."
                ) from exc

        except json.JSONDecodeError as exc:
            logger.error("Failed to parse Coral async JSON response: %s", str(exc))
            raise RuntimeError(f"Coral JSON parse error: {str(exc)}") from exc

        except Exception as exc:
            logger.error(
                "Coral async query error on attempt %s: %s",
                attempt + 1,
                str(exc),
            )
            if attempt == attempts - 1:
                raise

    return []


async def coral_query_in_executor(
    sql: str,
    params: dict | None = None,
) -> list[dict]:
    """Run synchronous ``coral_query`` on a dedicated bounded executor pool."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(get_coral_executor(), coral_query, sql, params)
