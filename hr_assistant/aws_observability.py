"""Structured CloudWatch EMF/direct metrics, CloudWatch Logs, and optional AWS X-Ray tracing."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import queue
import socket
import sys
import threading
import time

import boto3

from hr_assistant import config
from hr_assistant.logger import get_logger

logger = get_logger(__name__)
_cw_log_handler_installed = False


def _push_cloudwatch_metric(
    metric_name: str,
    value: float,
    unit: str,
    dims: dict[str, str],
) -> None:
    """Push one metric data point directly to AWS CloudWatch via boto3."""
    try:
        cw = boto3.client("cloudwatch", region_name=config.AWS_REGION)
        cw.put_metric_data(
            Namespace=config.CLOUDWATCH_NAMESPACE,
            MetricData=[
                {
                    "MetricName": metric_name,
                    "Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()],
                    "Timestamp": datetime.now(timezone.utc),
                    "Value": float(value),
                    "Unit": unit,
                }
            ],
        )
    except Exception as exc:
        logger.warning("Failed to push metric '%s' to CloudWatch: %s", metric_name, exc)


def emit_cloudwatch_metric(
    metric_name: str,
    value: float,
    unit: str = "Count",
    dimensions: dict[str, str] | None = None,
    properties: dict | None = None,
) -> dict:
    """Emit CloudWatch EMF JSON to stdout and optionally push via boto3 PutMetricData."""
    dims = dimensions or {"Environment": "production", "Provider": config.LLM_PROVIDER}
    payload = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": config.CLOUDWATCH_NAMESPACE,
                    "Dimensions": [list(dims.keys())],
                    "Metrics": [{"Name": metric_name, "Unit": unit}],
                }
            ],
        },
        **dims,
        metric_name: value,
    }
    if properties:
        payload.update(properties)

    print(json.dumps(payload), flush=True)
    if getattr(config, "CLOUDWATCH_PUSH_METRICS", False):
        threading.Thread(
            target=_push_cloudwatch_metric,
            args=(metric_name, value, unit, dims),
            daemon=True,
        ).start()
    return payload


class CloudWatchLogHandler(logging.Handler):
    """Non-blocking Python logging handler that streams app logs to CloudWatch Logs."""

    def __init__(self, log_group: str, stream_name: str | None = None, region_name: str | None = None):
        super().__init__()
        self.log_group = log_group
        self.stream_name = stream_name or f"{socket.gethostname()}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
        self.region_name = region_name or config.AWS_REGION
        self._queue: queue.Queue = queue.Queue(maxsize=1000)
        self._stream_ready = False
        self._worker = threading.Thread(target=self._drain_loop, daemon=True)
        self._worker.start()

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(("botocore", "urllib3", "boto3")):
            return
        try:
            event = {"timestamp": int(record.created * 1000), "message": self.format(record)}
            self._queue.put_nowait(event)
        except queue.Full:
            pass

    def _ensure_stream(self, client) -> None:
        if self._stream_ready:
            return
        try:
            client.create_log_group(logGroupName=self.log_group)
        except Exception as exc:
            err_text = str(exc)
            if "ResourceAlreadyExistsException" not in err_text and "AccessDeniedException" not in err_text:
                raise
        try:
            client.create_log_stream(logGroupName=self.log_group, logStreamName=self.stream_name)
        except Exception as exc:
            if "ResourceAlreadyExistsException" not in str(exc):
                raise
        self._stream_ready = True

    def _send_batch(self, client, batch: list[dict]) -> None:
        if not batch:
            return
        self._ensure_stream(client)
        batch.sort(key=lambda item: item["timestamp"])
        client.put_log_events(
            logGroupName=self.log_group,
            logStreamName=self.stream_name,
            logEvents=batch,
        )

    def _drain_loop(self) -> None:
        client = boto3.client("logs", region_name=self.region_name)
        while True:
            first = self._queue.get()
            batch = [first]
            while len(batch) < 25:
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            try:
                self._send_batch(client, batch)
            except Exception as exc:
                # Write directly to stderr so IAM/credential issues are visible without recursion
                print(f"[CloudWatchLogHandler] Failed to send logs to '{self.log_group}': {exc}", file=sys.stderr)


def configure_cloudwatch_logging() -> bool:
    """Attach CloudWatchLogHandler to the root logger when CLOUDWATCH_LOG_GROUP is set."""
    global _cw_log_handler_installed
    log_group = getattr(config, "CLOUDWATCH_LOG_GROUP", None)
    if not log_group or _cw_log_handler_installed:
        return False

    handler = CloudWatchLogHandler(log_group=log_group, region_name=config.AWS_REGION)
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s"))
    logging.getLogger().addHandler(handler)
    _cw_log_handler_installed = True
    logger.info("Streaming logs to AWS CloudWatch Log Group '%s'", log_group)
    return True


@contextmanager
def xray_subsegment(name: str, annotations: dict | None = None):
    """Wrap a code block in an AWS X-Ray subsegment when ENABLE_XRAY=true."""
    if not config.ENABLE_XRAY:
        yield None
        return

    try:
        from aws_xray_sdk.core import xray_recorder
    except ImportError:
        logger.debug("aws-xray-sdk is not installed; skipping X-Ray subsegment '%s'", name)
        yield None
        return

    subsegment = xray_recorder.begin_subsegment(name)
    try:
        if annotations and subsegment is not None:
            for k, v in annotations.items():
                subsegment.put_annotation(k, v)
        yield subsegment
    except Exception as exc:
        if subsegment is not None:
            subsegment.add_exception(exc, stack=None)
        raise
    finally:
        xray_recorder.end_subsegment()


def configure_xray(app, service_name: str = "hr-policy-assistant") -> bool:
    """Attach AWS X-Ray middleware to a FastAPI app when ENABLE_XRAY=true."""
    if not config.ENABLE_XRAY:
        return False

    try:
        from aws_xray_sdk.core import patch_all, xray_recorder
        from starlette.middleware.base import BaseHTTPMiddleware
    except ImportError:
        logger.warning("ENABLE_XRAY=true but aws-xray-sdk is not installed.")
        return False

    xray_recorder.configure(service=service_name)
    patch_all()

    class XRayFastAPIMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            segment = xray_recorder.begin_segment(f"{service_name}:{request.url.path}")
            try:
                if segment is not None:
                    segment.put_http_meta("method", request.method)
                    segment.put_http_meta("url", str(request.url))
                response = await call_next(request)
                if segment is not None:
                    segment.put_http_meta("status", response.status_code)
                return response
            except Exception as exc:
                if segment is not None:
                    segment.add_exception(exc, stack=None)
                raise
            finally:
                xray_recorder.end_segment()

    app.add_middleware(XRayFastAPIMiddleware)
    logger.info("AWS X-Ray middleware enabled for '%s'", service_name)
    return True
