"""Structured CloudWatch EMF metrics and optional AWS X-Ray request tracing."""

from contextlib import contextmanager
import json
import time

from hr_assistant import config
from hr_assistant.logger import get_logger

logger = get_logger(__name__)


def emit_cloudwatch_metric(
    metric_name: str,
    value: float,
    unit: str = "Count",
    dimensions: dict[str, str] | None = None,
    properties: dict | None = None,
) -> dict:
    """Emit a CloudWatch Embedded Metric Format (EMF) JSON record to stdout.

    CloudWatch Logs in Lambda and EKS Container Insights automatically parses EMF
    records into custom CloudWatch Metrics without blocking API calls.
    """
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
    return payload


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
