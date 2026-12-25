import asyncio
import csv
import re
from datetime import datetime
import sqlite3
from threading import BoundedSemaphore
from time import time
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.responses import JSONResponse

from .market_data_routes import market_data_user_id
from .services.nasdaq_gex_import import CHART, MAX_BYTES, parse_chain
from .services.nasdaq_gex_store import preview, save, snapshot, store_path
from .services.probabilistic_shadow import scope_hash

router = APIRouter(prefix="/api/market-data/nasdaq-gex", tags=["market-data"])
_imports = BoundedSemaphore(1)
_reads = BoundedSemaphore(2)
_chain_reads = BoundedSemaphore(2)


@router.get("/terminal")
async def terminal_chain(contract: str = Query(max_length=40), source: Literal["qqq", "nq"] = "qqq",
                         scope: str = Query("auto", pattern=r"^(auto|today|next|week|all|\d{4}-\d{2}-\d{2})$"),
                         user: str = Depends(market_data_user_id), detail: bool = True, known: str | None = None):
    from .services.qqq_collector import collector
    from .services.qqq_levels import CONTRACT
    from .services.terminal_options import terminal_qqq, qqq_inputs

    match = CONTRACT.fullmatch(contract)
    if not match:
        raise HTTPException(422, "Select a dated MNQ or NQ delivery.")
    owner, now = scope_hash(str(user)), time()
    inputs = qqq_inputs(collector, owner, contract, scope, now) if source == "qqq" else None

    def read():
        if not _chain_reads.acquire(blocking=False):
            raise HTTPException(429, "Options chain reader is busy.")
        try:
            # The native model always uses the corresponding MNQ delivery as its chart basis.
            result = terminal_qqq(*inputs, contract=contract, scope=scope, detail=detail, known=known) if inputs else snapshot(
                store_path(owner), "CON.F.US.MNQ." + match[1], now, scope, terminal=True,
                detail=detail, known=known)
            return JSONResponse(result, headers={"Cache-Control": "private, no-store"})
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise HTTPException(503, "Option chain unavailable.") from exc
        finally:
            _chain_reads.release()

    return await asyncio.to_thread(read)


@router.get("/terminal/context")
async def terminal_context(response: Response, contract: str = Query(max_length=40),
                           user: str = Depends(market_data_user_id)):
    from .services.qqq_levels import CONTRACT
    from .services.webull_context import view
    if not CONTRACT.fullmatch(contract):
        raise HTTPException(422, "Select a dated MNQ or NQ delivery.")
    response.headers["Cache-Control"] = "private, no-store"
    return view(scope_hash(str(user)), contract, time())


@router.get("/terminal/spy")
async def terminal_spy(response: Response, contract: str = Query(max_length=40),
                       user: str = Depends(market_data_user_id)):
    from .services.qqq_collector import collector
    from .services.qqq_levels import CONTRACT
    if not CONTRACT.fullmatch(contract) and not re.fullmatch(r"CON\.F\.US\.MES\.[HMUZ]\d{2}", contract):
        raise HTTPException(422, "Select a dated MES, MNQ or NQ delivery.")
    response.headers["Cache-Control"] = "private, no-store"
    now = time()
    active = collector.spy_study
    if not active or active[0] != scope_hash(str(user)) or active[0] != collector.owner:
        return dict(status="unavailable", server_time=now)
    return active[1].chart(contract, now)


@router.get("/qqq")
async def qqq_levels(response: Response, contract: str = Query(max_length=40),
                     scope: Literal["auto", "today", "nearest", "week", "all"] = "auto",
                     user: str = Depends(market_data_user_id)):
    from .services.qqq_collector import collector
    from .services.qqq_levels import CONTRACT
    if not CONTRACT.fullmatch(contract):
        raise HTTPException(422, "Select a dated MNQ or NQ delivery.")
    response.headers["Cache-Control"] = "private, no-store"
    return collector.view(scope_hash(str(user)), contract, scope, time())


def _cutoff(as_of):
    now = time()
    if as_of is None:
        return now
    if as_of.utcoffset() is None or as_of.timestamp() > now:
        raise HTTPException(422, "Choose a past time with an explicit UTC offset.")
    return as_of.timestamp()


@router.get("/qqq/at")
def qqq_at(response: Response, contract: str, as_of: datetime, user: str = Depends(market_data_user_id)):
    from .services.qqq_history import lookup
    from .services.qqq_levels import CONTRACT
    if not CONTRACT.fullmatch(contract):
        raise HTTPException(422, "Select a dated MNQ or NQ delivery.")
    response.headers["Cache-Control"] = "private, no-store"
    cutoff = _cutoff(as_of)
    if not _reads.acquire(blocking=False):
        raise HTTPException(429, "Options history is busy.")
    try:
        return dict(cutoff=cutoff, snapshot=lookup(user, contract, cutoff))
    finally:
        _reads.release()


@router.get("/levels")
def get_levels(response: Response, contract: str = Query(max_length=40), as_of: datetime | None = None,
               scope: Literal["all","today"]="all", mode: Literal["auto","daily","intraday","live"]="auto",
               reconstruct: bool=False, strike: float | None=Query(None, gt=0, le=1e7),
               user: str=Depends(market_data_user_id)):
    at = _cutoff(as_of)
    if not _reads.acquire(blocking=False):
        raise HTTPException(429, "GEX reader is busy. Retry shortly.")
    try:
        response.headers["Cache-Control"] = "no-store"
        return snapshot(store_path(scope_hash(str(user))), contract, at, scope, mode, reconstruct, strike)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (OSError,sqlite3.Error) as exc:
        raise HTTPException(503, "GEX storage is unavailable.") from exc
    finally:
        _reads.release()


@router.get("/entry-tape")
def get_entry_tape(contract: str, as_of: datetime, user: str=Depends(market_data_user_id)):
    from .services.nasdaq_gex_tape import entry_tape
    at = _cutoff(as_of)
    if not CHART.fullmatch(contract):
        raise HTTPException(422, "Select a dated MNQ delivery.")
    if not _reads.acquire(blocking=False):
        raise HTTPException(429, "Recorded market context is busy.")
    try:
        return entry_tape(scope_hash(str(user)), contract, at)
    except (RuntimeError,ValueError,OSError,sqlite3.Error) as exc:
        raise HTTPException(503, "Recorded market context is unavailable.") from exc
    finally:
        _reads.release()


@router.post("/imports/{action}")
def import_file(action: Literal["preview","confirm"], file: UploadFile=File(), source: str=Form("", max_length=120),
                trade_date: str=Form("", max_length=10), stage: str=Form("unclassified", max_length=20),
                published_at: str=Form("", max_length=40), expected_id: str=Form("", max_length=64),
                user: str=Depends(market_data_user_id)):
    if not _imports.acquire(blocking=False):
        raise HTTPException(429, "Another GEX import is in progress.")
    try:
        raw = file.file.read(MAX_BYTES+1)
        chain = parse_chain(raw, source=source, trade_date=trade_date, stage=stage, published_at=published_at, now=time())
        path = store_path(scope_hash(str(user)))
        if action == "preview":
            return preview(path, chain)
        if expected_id != chain["id"]:
            raise HTTPException(409, "Preview this exact file and metadata before importing.")
        return save(path, chain, raw)
    except (ValueError,csv.Error) as exc:
        raise HTTPException(422, str(exc)) from exc
    except (OSError,sqlite3.Error) as exc:
        raise HTTPException(503, "GEX storage is unavailable or at capacity.") from exc
    finally:
        _imports.release()
