"""IPCServer — Unix 도메인 소켓 기반 IPC 서버."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import socket
import struct
import uuid
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from ante.contracts.helpers import ipc_error_payload
from ante.contracts.request_errors import RequestValidationError
from ante.ipc import protocol
from ante.ipc.exceptions import MessageTooLargeError

if TYPE_CHECKING:
    from ante.core.registry import ServiceRegistry
    from ante.ipc.registry import CommandRegistry, CommandSpec

logger = logging.getLogger(__name__)

_SOCKET_PROBE_SECONDS = 1.0
SIGNAL_OUT_QUEUE_MAX = 512
SIGNAL_INFLIGHT_GRACE = 2.0
_EXPECTED_DISPATCH_REJECT_CODES = frozenset(
    {
        "INVALID_SIGNAL_KEY",
        "BOT_NOT_RUNNING",
        "BOT_NOT_ACCEPTING_SIGNALS",
        "BOT_SIGNAL_CHANNEL_BUSY",
        "MALFORMED_REQUEST",
        "BOT_NOT_FOUND",
        "BOT_ALREADY_EXISTS",
        "ACCOUNT_SUSPENDED",
    }
)


def _escaped(part: str | int) -> str:
    if not isinstance(part, str):
        return str(part)
    return "".join(
        ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii")
        for ch in part
    )


def _field_path(loc: tuple[str | int, ...]) -> str:
    return ".".join(_escaped(part) for part in loc)


def _json_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _text_bytes(text: str) -> int:
    return _json_bytes(text) - _json_bytes("")


def _message_budget(request_id: Any) -> int:
    """검증 오류 응답이 한 프레임에 들도록 message에 남는 바이트 수."""
    frame = {
        "id": request_id,
        "status": "error",
        "error": {"code": RequestValidationError.code, "message": ""},
    }
    return protocol.MAX_MESSAGE_SIZE - _json_bytes(frame)


def _shortened(head: str, fields: list[str], budget: int) -> str:
    """앞에서부터 들어가는 필드만 싣고 나머지를 「외 N건」으로 센다."""
    used = _text_bytes(head)
    loaded = 0
    for field in fields:
        cost = _text_bytes(field) + (_text_bytes(", ") if loaded else 0)
        tail = _text_bytes(f" 외 {len(fields) - loaded - 1}건")
        if used + cost + tail > budget:
            break
        used += cost
        loaded += 1
    if not loaded:
        return f"{head}외 {len(fields)}건"
    return f"{head}{', '.join(fields[:loaded])} 외 {len(fields) - loaded}건"


def _validation_message(command: str, exc: ValidationError, budget: int) -> str:
    errors = exc.errors(include_url=False, include_input=False, include_context=False)
    fields = [
        f"{_field_path(error['loc']) or 'args'}({error['type']})" for error in errors
    ]
    head = f"{command} 인자 검증 실패: "
    message = head + ", ".join(fields)
    if _text_bytes(message) <= budget:
        return message
    return _shortened(head, fields, budget)


def _validated_args(spec: CommandSpec, args: Any, request_id: Any) -> Any:
    try:
        return spec.request_model.model_validate(args)
    except ValidationError as exc:
        message = _validation_message(spec.name, exc, _message_budget(request_id))
        raise RequestValidationError(message) from None


def _logged_expected_reject(
    command: str, exc: Exception, error: dict[str, Any]
) -> bool:
    if isinstance(exc, RequestValidationError):
        logger.warning("IPC 요청 검증 거부: %s", error["message"])
        return True
    if error["code"] in _EXPECTED_DISPATCH_REJECT_CODES:
        logger.warning("IPC request rejected: %s (%s)", command, error["code"])
        return True
    return False


def _encode_signal_frame(frame: dict[str, Any]) -> bytes:
    """signal.connect outbound 프레임을 length-prefixed 바이트로 직렬화."""
    payload = json.dumps(frame, default=str, ensure_ascii=False).encode("utf-8")
    if len(payload) > protocol.MAX_MESSAGE_SIZE:
        raise MessageTooLargeError(
            f"메시지 크기({len(payload)} bytes)가 "
            f"최대 제한({protocol.MAX_MESSAGE_SIZE} bytes)을 초과"
        )
    return struct.pack("!I", len(payload)) + payload


async def socket_answers(path: str) -> bool:
    """소켓 경로에 접속해 듣고 있는 서버가 있는지 본다.

    접속이 성공하거나 ``_SOCKET_PROBE_SECONDS`` 안에 끝나지 않으면 ``True``,
    접속 거부·소켓 아님·파일 없음이면 ``False``다. 그 밖의 ``OSError``는
    판정할 수 없으므로 그대로 올린다.
    """
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(path), _SOCKET_PROBE_SECONDS
        )
    except TimeoutError:
        return True
    except (ConnectionRefusedError, FileNotFoundError):
        return False
    except OSError as exc:
        if exc.errno == errno.ENOTSOCK:
            return False
        raise
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return True


def oserror_at(exc: OSError, path: str | Path) -> OSError:
    """``exc``와 같은 ``errno``와 사유에 경로를 붙인 ``OSError``를 만든다.

    ``errno``가 없으면(너무 긴 소켓 경로) 원래의 문구 뒤에 경로를 붙인다.
    """
    if exc.errno is None:
        return OSError(f"{exc}: '{path}'")
    return OSError(exc.errno, exc.strerror or os.strerror(exc.errno), str(path))


def socket_answers_sync(path: str) -> bool:
    """이벤트 루프 없이 부르는 ``socket_answers``. 답이 같다.

    대기열이 차서 바로 돌아오는 접속도 듣는 서버가 있는 것으로 센다. 판정할 수
    없는 ``OSError``에는 경로를 붙여 올린다.
    """
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(_SOCKET_PROBE_SECONDS)
        try:
            probe.connect(path)
        except (TimeoutError, BlockingIOError):
            return True
        except (ConnectionRefusedError, FileNotFoundError):
            return False
        except OSError as exc:
            if exc.errno == errno.ENOTSOCK:
                return False
            raise oserror_at(exc, path) from exc
    return True


def _remove_stale_socket(path: Path) -> None:
    """응답하지 않는 낡은 소켓 파일을 지운다."""
    path.unlink(missing_ok=True)


def _socket_file_id(path: str) -> tuple[int, int]:
    """경로에 있는 파일의 (장치, inode)를 돌려준다."""
    st = os.stat(path)
    return (st.st_dev, st.st_ino)


def _unlink_if_bound(path: str, bound_id: tuple[int, int] | None) -> bool:
    """경로의 파일이 바인드했던 소켓과 같을 때만 지우고 지웠는지를 돌려준다."""
    if bound_id is None:
        return False
    try:
        current = _socket_file_id(path)
    except FileNotFoundError:
        return False
    except OSError:
        logger.warning("IPCServer 소켓 파일을 확인하지 못해 남겨 둔다: %s", path)
        return False
    if current != bound_id:
        logger.warning("IPCServer 소켓 파일이 바인드한 것과 달라 남겨 둔다: %s", path)
        return False
    Path(path).unlink(missing_ok=True)
    return True


class IPCServerState(Enum):
    """IPCServer lifecycle state. 표에 없는 전이는 상태를 바꾸지 않는다.

    * ``STOPPED`` → ``RUNNING``: ``start()`` 마지막에 전환.
    * ``RUNNING`` → ``SHUTTING_DOWN``: ``stop_accepting()`` 진입 직후
      (listener close 호출 **전**)에 전환. 이 시점부터 mutating dispatch는
      ``SERVICE_UNAVAILABLE``로 거부된다.
    * ``SHUTTING_DOWN`` → ``DRAINING``: ``stop_dispatching()`` 호출 시 전환.
    * ``DRAINING`` → ``STOPPED``: ``unlink_socket()`` 마지막에 전환.
    """

    RUNNING = "running"
    SHUTTING_DOWN = "shutting_down"
    DRAINING = "draining"
    STOPPED = "stopped"


IPC_SERVER_STATE_TRANSITIONS: dict[IPCServerState, set[IPCServerState]] = {
    IPCServerState.RUNNING: {
        IPCServerState.SHUTTING_DOWN,
        IPCServerState.DRAINING,
        IPCServerState.STOPPED,
    },
    IPCServerState.SHUTTING_DOWN: {
        IPCServerState.DRAINING,
        IPCServerState.STOPPED,
    },
    IPCServerState.DRAINING: {
        IPCServerState.STOPPED,
    },
    IPCServerState.STOPPED: {
        IPCServerState.RUNNING,
    },
}


class IPCServer:
    """Unix 도메인 소켓 IPC 서버."""

    def __init__(
        self,
        socket_path: str,
        service_registry: ServiceRegistry,
        command_registry: CommandRegistry,
    ) -> None:
        self._socket_path = socket_path
        self._service_registry = service_registry
        self._command_registry = command_registry
        self._server: asyncio.AbstractServer | None = None
        self._closing_server: asyncio.AbstractServer | None = None
        self._state: IPCServerState = IPCServerState.STOPPED
        self._bound_id: tuple[int, int] | None = None

    @property
    def socket_path(self) -> str:
        return self._socket_path

    @property
    def state(self) -> IPCServerState:
        """현재 lifecycle state (test/debug용 read-only view)."""
        return self._state

    async def start(self) -> None:
        """서버 시작(STOPPED에서만). 남은 소켓 파일에 응답이 있으면 실패, 낡았으면 교체.

        Python 3.13의 ``asyncio.start_unix_server``는 ``cleanup_socket`` 인자를
        받으며 기본값이 ``True``이다. 본 메서드는 ``cleanup_socket=False``를
        명시적으로 전달해 ``server.close()`` 시 socket 파일이 자동 unlink되지
        않게 만든다 — cold-path guard는 실행 잠금이 없을 때 살아 있는 PID와 소켓
        파일로 'active runtime'을 판정하므로, 소켓 파일은 shutdown 동안에도 남는다.
        """
        if IPCServerState.RUNNING not in IPC_SERVER_STATE_TRANSITIONS[self._state]:
            return
        path = Path(self._socket_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)

        if await socket_answers(self._socket_path):
            raise OSError(
                errno.EADDRINUSE,
                f"IPC 소켓에 응답하는 서버가 있다: {self._socket_path}",
            )
        _remove_stale_socket(path)

        self._server = await asyncio.start_unix_server(
            self._handle_connection,
            path=self._socket_path,
            cleanup_socket=False,
        )
        self._bound_id = _socket_file_id(self._socket_path)

        os.chmod(self._socket_path, 0o600)

        self._state = IPCServerState.RUNNING

        logger.info("IPCServer 시작: %s", self._socket_path)

    async def stop_accepting(self) -> None:
        """새 연결 수락 중지. 소켓 파일과 active 연결은 유지.

        cold-path guard가 실행 잠금이 없을 때도(살아 있는 PID와 소켓 파일)
        shutdown 동안 'active runtime'으로 판정하도록, 소켓 파일은
        ``unlink_socket()``이 호출되기 전까지 유지된다.

        listener close 호출 **전**에 state를 ``SHUTTING_DOWN``으로 전환해(표가
        허용할 때만) close 중의 mutating dispatch를 ``SERVICE_UNAVAILABLE``로
        거부한다. listener close는 상태와 관계없이 한다.
        """
        if IPCServerState.SHUTTING_DOWN in IPC_SERVER_STATE_TRANSITIONS[self._state]:
            self._state = IPCServerState.SHUTTING_DOWN

        if self._server:
            self._closing_server = self._server
            self._server.close()
            self._server = None
        logger.info("IPCServer 새 연결 수락 중지: %s", self._socket_path)

    async def drain_connections(self, timeout: float = 5.0) -> None:
        """active 연결을 timeout 안에 drain 시도. TimeoutError 삼키고 진행.

        ``stop_accepting()``이 보존한 ``_closing_server`` reference를 사용해
        ``wait_closed()``를 호출한다. timeout 초과 시 경고 로그를 남기고
        lifecycle은 계속 진행한다 (강제 종료는 asyncio 루프가 처리).
        """
        closing = self._closing_server
        if closing is None:
            return
        try:
            await asyncio.wait_for(closing.wait_closed(), timeout=timeout)
        except TimeoutError:
            logger.warning(
                "IPCServer drain_connections 타임아웃: %s (%.1fs) — 강제 진행",
                self._socket_path,
                timeout,
            )
        finally:
            self._closing_server = None

    def stop_dispatching(self) -> None:
        """active connection의 추가 dispatch를 모두 거부하도록 전환.

        ``stop_accepting()`` 이후에도 기존 연결은 살아 있을 수 있다.
        ``SHUTTING_DOWN`` 초기 구간에서는 read-only 조회를 허용하지만, broker
        disconnect/DB close 같은 리소스 종료 직전에는 read-only도 closed
        resource를 밟을 수 있으므로 이 메서드로 전 명령 reject 상태에 들어간다.
        """
        if IPCServerState.DRAINING not in IPC_SERVER_STATE_TRANSITIONS[self._state]:
            return
        self._state = IPCServerState.DRAINING
        logger.info("IPCServer dispatch 거부 시작: %s", self._socket_path)

    def unlink_socket(self) -> None:
        """자기가 바인드한 소켓 파일만 제거. lifecycle 마지막 단계에서 호출.

        지금 경로의 파일이 바인드 때의 장치·inode와 같을 때만 지우고, 바인드한
        적이 없으면 지우지 않는다. 메서드 종료 시 state를 ``STOPPED``으로 전환한다.
        """
        if IPCServerState.STOPPED not in IPC_SERVER_STATE_TRANSITIONS[self._state]:
            return
        bound_id, self._bound_id = self._bound_id, None
        removed = _unlink_if_bound(self._socket_path, bound_id)
        self._state = IPCServerState.STOPPED
        logger.info(
            "IPCServer 소켓 파일 %s: %s",
            "제거" if removed else "유지",
            self._socket_path,
        )

    async def stop(self) -> None:
        """기존 호출자 호환 facade. listener close → drain → unlink.

        내부 메서드들이 lifecycle state 전환을 담당한다 —
        ``stop_accepting()``이 SHUTTING_DOWN, ``stop_dispatching()``이 DRAINING,
        ``unlink_socket()``이 STOPPED.
        """
        await self.stop_accepting()
        self.stop_dispatching()
        await self.drain_connections()
        self.unlink_socket()

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """클라이언트 연결 처리. 요청을 읽고 응답을 보낸다."""
        try:
            while True:
                try:
                    request = await protocol.decode(reader)
                except asyncio.IncompleteReadError:
                    break
                except MessageTooLargeError as e:
                    response = {
                        "id": None,
                        "status": "error",
                        "error": {
                            "code": "MESSAGE_TOO_LARGE",
                            "message": str(e),
                        },
                    }
                    data = await protocol.encode(response)
                    writer.write(data)
                    await writer.drain()
                    break

                if not isinstance(request, dict):
                    response = self._malformed_request("요청은 JSON object여야 합니다")
                    data = await protocol.encode(response)
                    writer.write(data)
                    await writer.drain()
                    break

                response = await self._dispatch(request)

                result = response.get("result")
                if (
                    response.get("status") == "ok"
                    and isinstance(result, dict)
                    and result.get("_stream") == "signal.connect"
                ):
                    result.pop("_stream", None)
                    session_id = result["session_id"]
                    bot_id = result["bot_id"]
                    reg = getattr(
                        self._service_registry, "signal_channel_registry", None
                    )
                    try:
                        ack = await protocol.encode(response)
                        writer.write(ack)
                        await writer.drain()
                    except Exception:
                        if reg is not None:
                            reg.unregister(bot_id, session_id)
                        raise
                    await self._run_signal_stream(reader, writer, bot_id, session_id)
                    return

                data = await protocol.encode(response)
                writer.write(data)
                await writer.drain()
        except Exception:
            logger.exception("IPC 연결 처리 중 오류")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    def _service_unavailable(request_id: str, message: str) -> dict[str, Any]:
        """``SERVICE_UNAVAILABLE`` error 응답 dict 생성."""
        return {
            "id": request_id,
            "status": "error",
            "error": {
                "code": "SERVICE_UNAVAILABLE",
                "message": message,
            },
        }

    @staticmethod
    def _malformed_request(message: str) -> dict[str, Any]:
        """``MALFORMED_REQUEST`` error 응답 dict 생성."""
        return {
            "id": None,
            "status": "error",
            "error": {
                "code": "MALFORMED_REQUEST",
                "message": message,
            },
        }

    @staticmethod
    def _service_not_configured(request_id: str, service_name: str) -> dict[str, Any]:
        """``SERVICE_NOT_CONFIGURED`` error 응답 dict 생성."""
        return {
            "id": request_id,
            "status": "error",
            "error": {
                "code": "SERVICE_NOT_CONFIGURED",
                "message": (f"의존 서비스가 구성되지 않았습니다: {service_name}"),
            },
        }

    def _missing_required_service(self, spec_required: frozenset[str]) -> str | None:
        """``required_services`` preflight — 부재한 service 중 이름순 첫 이름 반환."""
        for service_name in sorted(spec_required):
            if getattr(self._service_registry, service_name, None) is None:
                return service_name
        return None

    async def _dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        """요청을 적절한 핸들러로 라우팅."""
        request_id = request.get("id", str(uuid.uuid4()))
        command = request.get("command", "")
        args = request.get("args", {})
        actor = request.get("actor", "ipc")

        if self._state in {IPCServerState.DRAINING, IPCServerState.STOPPED}:
            message = (
                "서버 리소스 종료 중입니다. IPC 명령을 받지 않습니다."
                if self._state == IPCServerState.DRAINING
                else "서버가 종료되었습니다."
            )
            return self._service_unavailable(request_id, message)

        spec = self._command_registry.get(command)
        if spec is None:
            return {
                "id": request_id,
                "status": "error",
                "error": {
                    "code": "UNKNOWN_COMMAND",
                    "message": f"미등록 커맨드: {command}",
                },
            }

        if self._state == IPCServerState.SHUTTING_DOWN and spec.is_mutating:
            return self._service_unavailable(
                request_id,
                "서버가 종료 중입니다. 변경 명령을 받지 않습니다.",
            )

        missing = self._missing_required_service(spec.required_services)
        if missing is not None:
            return self._service_not_configured(request_id, missing)

        try:
            args = _validated_args(spec, args, request_id)
            result = await spec.handler(self._service_registry, args, actor)
        except Exception as e:
            error = ipc_error_payload(e)
            if not _logged_expected_reject(command, e, error):
                logger.exception("IPC 커맨드 실행 오류: %s", command)
            return {
                "id": request_id,
                "status": "error",
                "error": error,
            }
        detail = result.pop("_audit_detail", None) if isinstance(result, dict) else None
        await self._record_audit(spec, command, actor, detail)
        return {
            "id": request_id,
            "status": "ok",
            "result": result,
        }

    async def _record_audit(
        self, spec: CommandSpec, command: str, actor: str, detail: Any
    ) -> None:
        """성공한 명령의 감사를 남기고, 실패하면 오류 로그와 운영자 알림만 남긴다."""
        if spec.audit_action is None:
            return
        audit_logger = getattr(self._service_registry, "audit_logger", None)
        if audit_logger is None:
            return
        if not isinstance(detail, dict):
            detail = {}
        try:
            await audit_logger.log(
                member_id=detail.get("member_id") or actor,
                action=spec.audit_action,
                resource=detail.get("resource") or "",
                detail=detail.get("detail") or "",
                ip=detail.get("ip") or "",
            )
        except Exception:
            logger.exception(
                "IPC 명령은 성공했으나 감사 기록 실패: %s (actor=%s)", command, actor
            )
            await self._notify_audit_failure(command)

    async def _notify_audit_failure(self, command: str) -> None:
        """감사 기록 실패를 운영자 알림으로 내고, 알림의 실패는 로그만 남긴다."""
        notify = getattr(self._service_registry, "notify_operator", None)
        if notify is None:
            return
        try:
            await notify(
                "감사 기록 실패",
                f"IPC 명령 {command} 는 실행됐지만 감사 기록을 남기지 못했습니다. "
                "서버 오류 로그를 확인하세요.",
            )
        except Exception:
            logger.exception("감사 기록 실패 알림 발행 실패: %s", command)

    async def _run_signal_stream(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        bot_id: str,
        session_id: str,
    ) -> None:
        """signal.connect Phase-C 스트림 host."""
        from ante.bot.signal_channel import SignalChannel

        reg = getattr(self._service_registry, "signal_channel_registry", None)
        svc = self._service_registry
        bot = svc.bot_manager.get_bot(bot_id)
        if bot is None:
            if reg is not None:
                reg.unregister(bot_id, session_id)
            return

        out_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=SIGNAL_OUT_QUEUE_MAX
        )
        write_lock = asyncio.Lock()
        flush_done = asyncio.Event()
        closing_event = asyncio.Event()

        def _force_closed_frame(reason: str) -> None:
            """``{closed,reason}`` force-slot enqueue(QueueFull→1 drop 후 재시도)."""
            frame = {"type": "closed", "reason": reason}
            try:
                out_queue.put_nowait(frame)
            except asyncio.QueueFull:
                try:
                    out_queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                with contextlib.suppress(asyncio.QueueFull):
                    out_queue.put_nowait(frame)

        def _trigger_lagged() -> None:
            """disconnect-laggard teardown (INV-OUT-6). idempotent."""
            if closing_event.is_set():
                return
            channel.mark_closed()
            with contextlib.suppress(asyncio.QueueFull):
                out_queue.put_nowait({"type": "error", "message": "stream_lagged"})
            _force_closed_frame("lagged")
            closing_event.set()

        def _enqueue(frame: dict[str, Any]) -> None:
            """sink 콜백 — out_queue 에 put_nowait, QueueFull 이면 laggard teardown."""
            try:
                out_queue.put_nowait(frame)
            except asyncio.QueueFull:
                _trigger_lagged()

        channel = SignalChannel(
            bot,
            svc.eventbus,
            bot._ctx,
            sink=_enqueue,
            is_full=out_queue.full,
            on_lagged=_trigger_lagged,
        )
        channel._subscribe_events()

        handle = reg.get(bot_id, session_id) if reg is not None else None
        if handle is not None:
            handle.out_queue = out_queue
            handle.on_closed = channel.mark_closed
            handle.closing_event = closing_event

        if reg is not None and handle is not None:
            rotated = reg.current_generation(bot_id) != handle.generation
            if handle.closed or rotated:
                if rotated and not handle.closed:
                    handle.close("rotated")
                reason = (
                    handle._pending_close_reason or handle.close_reason or "rotated"
                )
                await self._self_close_signal_stream(
                    channel, writer, reason, reg, bot_id, session_id
                )
                return

        try:
            await self._drive_signal_stream(
                reader,
                writer,
                channel,
                out_queue,
                write_lock,
                flush_done,
                closing_event,
                handle,
            )
        finally:
            channel.mark_closed()
            channel._unsubscribe_events()
            if reg is not None:
                reg.unregister(bot_id, session_id)

    async def _self_close_signal_stream(
        self,
        channel: object,
        writer: asyncio.StreamWriter,
        reason: str,
        reg: object,
        bot_id: str,
        session_id: str,
    ) -> None:
        """adopt-time self-close (F4) — single closed frame flush 후 정리."""
        try:
            try:
                frame = _encode_signal_frame({"type": "closed", "reason": reason})
                writer.write(frame)
                await writer.drain()
            except (BrokenPipeError, OSError, MessageTooLargeError):
                pass
        finally:
            channel.mark_closed()  # type: ignore[attr-defined]
            channel._unsubscribe_events()  # type: ignore[attr-defined]
            if reg is not None:
                reg.unregister(bot_id, session_id)  # type: ignore[attr-defined]

    async def _drive_signal_stream(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        channel: object,
        out_queue: asyncio.Queue[dict[str, Any]],
        write_lock: asyncio.Lock,
        flush_done: asyncio.Event,
        closing_event: asyncio.Event,
        handle: object,
    ) -> None:
        """read_task + writer_task + closing supervisor 를 구동·정리한다."""

        async def _writer_loop() -> None:
            while True:
                frame = await out_queue.get()
                try:
                    data = _encode_signal_frame(frame)
                except MessageTooLargeError:
                    try:
                        data = _encode_signal_frame(
                            {"type": "error", "message": "result_too_large"}
                        )
                    except MessageTooLargeError:
                        continue
                    async with write_lock:
                        writer.write(data)
                        await writer.drain()
                    continue
                async with write_lock:
                    writer.write(data)
                    await writer.drain()
                if frame.get("type") == "closed":
                    flush_done.set()
                    return

        async def _reader_loop() -> None:
            while True:
                try:
                    msg = await protocol.decode(reader)
                except asyncio.IncompleteReadError:
                    return
                except MessageTooLargeError:
                    return
                await channel._handle_message(msg)  # type: ignore[attr-defined]

        read_task = asyncio.ensure_future(_reader_loop())
        writer_task = asyncio.ensure_future(_writer_loop())
        if handle is not None:
            handle.read_task = read_task  # type: ignore[attr-defined]
            handle.writer_task = writer_task  # type: ignore[attr-defined]

        closing_waiter = asyncio.ensure_future(closing_event.wait())
        try:
            await asyncio.wait(
                [read_task, writer_task, closing_waiter],
                return_when=asyncio.FIRST_COMPLETED,
            )

            daemon_close = closing_event.is_set()
            await self._initiate_close(
                channel,
                read_task,
                writer_task,
                flush_done,
                daemon_close=daemon_close,
            )
        finally:
            if not closing_waiter.done():
                closing_waiter.cancel()
            for task in (read_task, writer_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(
                read_task,
                writer_task,
                closing_waiter,
                return_exceptions=True,
            )

    async def _initiate_close(
        self,
        channel: object,
        read_task: asyncio.Task[Any],
        writer_task: asyncio.Task[Any],
        flush_done: asyncio.Event,
        *,
        daemon_close: bool,
    ) -> None:
        """teardown async 순서 (F2, INV-OUT-8)."""
        channel.mark_closed()  # type: ignore[attr-defined]

        inflight = getattr(channel, "_inflight", None)
        if inflight is not None and not inflight.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(inflight), timeout=SIGNAL_INFLIGHT_GRACE
                )
            except (TimeoutError, Exception):
                pass

        if not read_task.done():
            read_task.cancel()

        if daemon_close and not writer_task.done():
            if flush_done.is_set():
                with contextlib.suppress(Exception):
                    await writer_task
            else:
                try:
                    await asyncio.wait_for(
                        asyncio.shield(flush_done.wait()),
                        timeout=SIGNAL_INFLIGHT_GRACE,
                    )
                    with contextlib.suppress(Exception):
                        await writer_task
                except TimeoutError:
                    writer_task.cancel()
        elif not writer_task.done():
            writer_task.cancel()

        with contextlib.suppress(asyncio.CancelledError, Exception):
            await read_task
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await writer_task
