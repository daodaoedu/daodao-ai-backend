import hmac
import time

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_fastapi_instrumentator import Instrumentator, metrics
from slowapi import _rate_limit_exceeded_handler
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from src.config import get_settings
from src.middleware.limiter import limiter


def setup_middlewares(app: FastAPI):
    settings = get_settings()
    # === Rate Limiter ===

    app.state.limiter = limiter
    app.add_exception_handler(429, _rate_limit_exceeded_handler)

    # === CORS ===
    if settings.environment == "development":
        origins = [
            "https://app-dev.daodao.so",
            "https://app-feat.daodao.so",
            "http://localhost:8002",
            "http://localhost:3001",
            "http://localhost:3002",
        ]
    else:
        origins = ["https://app.daodao.so"]

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,  # 先允許所有, 可改為指定 domain
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # === TrustedHost ===
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=[
            "localhost",
            "127.0.0.1",
            "server-ai.daodao.so",
            "dao-server-ai.daodao.so",
            "ai-dev.daodao.so",
            "ai.daodao.so",
            "admin.daodao.so",
            "admin-dev.daodao.so",
            "backend-dev",
            "backend-prod",
        ],
    )

    # === Session ===
    # app.add_middleware(SessionMiddleware, secret_key="super-secret-session-key")

    # === Logging Middleware ===
    class LoggingMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            start = time.time()
            response: Response = await call_next(request)
            duration = round(time.time() - start, 3)
            print(
                f"{request.method} {request.url.path} - {response.status_code} ({duration}s)"
            )
            return response

    app.add_middleware(LoggingMiddleware)

    # 這裡只守 /metrics。一般 API 不做全域 API key 檢查：瀏覽器端點（feed、users、
    # recommendation、insight、admin）靠 JWT 或公開讀取，f2e web／mobile 都不送 x-api-key；
    # 服務間端點（cohort-summary、encouragement）在 router 掛 require_service_caller，
    # 任何 ENVIRONMENT 都要 X-Service-Token。
    class MetricsAuthMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            if request.url.path.rstrip("/") == "/metrics":
                secret = settings.metrics_secret
                scheme, _, credential = request.headers.get(
                    "authorization", ""
                ).partition(" ")
                if (
                    not secret.strip()
                    or scheme.lower() != "bearer"
                    or not hmac.compare_digest(
                        credential.encode("utf-8"), secret.encode("utf-8")
                    )
                ):
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Forbidden: Invalid metrics credential"},
                    )
            return await call_next(request)

    app.add_middleware(MetricsAuthMiddleware)

    # === Prometheus Instrumentator ===
    # /metrics endpoint for Prometheus to scrape
    _ = (
        Instrumentator()
        .add(
            metrics.default(
                metric_namespace="daodao",  # Don't user -
                metric_subsystem="daodao-ai-backend",
                custom_labels={"environment": "backend", "app": "daodao-ai-backend"},
            )
        )
        .instrument(app)
        .expose(app)
    )

    return app
