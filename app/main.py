import asyncio
import os
from contextlib import asynccontextmanager

import chess
import chess.engine
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.engine import AnalysisSuperseded, StockfishEngine


DEFAULT_TIME_LIMIT = float(os.environ.get("ENGINE_TIME_LIMIT", "0.3"))
DEFAULT_DEPTH = int(os.environ.get("ENGINE_DEPTH", "16"))


class MoveRequest(BaseModel):
    moves: list[str] = Field(default_factory=list)
    depth: int = Field(default=DEFAULT_DEPTH, ge=1, le=30)
    time_limit: float = Field(default=DEFAULT_TIME_LIMIT, ge=0.1, le=2.0)


def create_board(moves: list[str]) -> chess.Board:
    board = chess.Board()
    for uci in moves:
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"Ungültiges Zugformat: {uci}")
        if move not in board.legal_moves:
            raise HTTPException(status_code=422, detail=f"Ungültiger Schachzug: {uci}")
        board.push(move)
    return board


def create_app(engine=None) -> FastAPI:
    engine_path = (
        os.environ.get("STOCKFISH_PATH")
        or os.environ.get("STOCKFISH_EXECUTABLE")
        or "/usr/games/stockfish"
    )
    chess_engine = engine if engine is not None else StockfishEngine(engine_path)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        if hasattr(chess_engine, "start"):
            try:
                chess_engine.start()
                print("Stockfish ist gestartet und bereit.")
            except Exception as error:
                # Die Website bleibt erreichbar; die API meldet den Engine-Fehler.
                print(f"Stockfish-Startfehler: {error}")
        yield
        if hasattr(chess_engine, "close"):
            chess_engine.close()

    application = FastAPI(title="Chess Best Move", lifespan=lifespan)
    application.state.engine = chess_engine
    application.mount("/static", StaticFiles(directory="app/static"), name="static")

    @application.get("/")
    async def home():
        return FileResponse("app/static/index.html")

    @application.get("/health")
    @application.get("/api/health")
    async def health():
        return {
            "status": "ok",
            "stockfish_ready": getattr(chess_engine, "ready", True),
        }

    @application.post("/api/analyze")
    async def analyze(request: MoveRequest):
        board = create_board(request.moves)
        if board.is_game_over():
            raise HTTPException(status_code=409, detail="Die Partie ist bereits beendet.")

        try:
            if isinstance(chess_engine, StockfishEngine):
                if not chess_engine.ready:
                    raise HTTPException(
                        status_code=503,
                        detail=chess_engine.error or "Stockfish ist momentan nicht bereit.",
                    )
                request_id = chess_engine.new_request()
                result = await asyncio.to_thread(
                    chess_engine.analyze, board, request.time_limit, request_id
                )
                uci = result["best_move"]
                evaluation = result.get("evaluation")
                depth = result.get("depth", 0)
            else:
                # Adapter für Tests und alternative Engine-Implementierungen.
                result = await asyncio.to_thread(chess_engine.best_move, board)
                uci = result["best_move"]
                evaluation = result.get("evaluation_cp", result.get("evaluation"))
                depth = result.get("depth", 0)

            move = chess.Move.from_uci(uci)
            if move not in board.legal_moves:
                raise RuntimeError("Die Engine hat einen ungültigen Zug geliefert.")

            return {
                "best_move": move.uci(),
                "uci": move.uci(),
                "best_move_san": board.san(move),
                "evaluation": evaluation,
                "evaluation_cp": evaluation,
                "depth": depth,
                "principal_variation": [move.uci()],
                "fen": board.fen(),
                "turn": "white" if board.turn == chess.WHITE else "black",
                "game_status": "in_progress",
            }
        except HTTPException:
            raise
        except AnalysisSuperseded:
            raise HTTPException(status_code=409, detail="Diese Analyse wurde durch eine neuere Stellung ersetzt.")
        except chess.engine.EngineError:
            raise HTTPException(status_code=503, detail="Stockfish konnte die Stellung nicht analysieren.")
        except Exception as error:
            raise HTTPException(status_code=500, detail=f"Fehler bei der Stockfish-Analyse: {error}")

    @application.post("/api/bot-move")
    async def bot_move(request: MoveRequest):
        """Return Stockfish's move for the bot in the standalone app."""
        board = create_board(request.moves)
        if board.is_game_over():
            raise HTTPException(status_code=409, detail="Die Partie ist bereits beendet.")

        try:
            if isinstance(chess_engine, StockfishEngine):
                if not chess_engine.ready:
                    raise HTTPException(
                        status_code=503,
                        detail=chess_engine.error or "Stockfish ist momentan nicht bereit.",
                    )
                request_id = chess_engine.new_request()
                result = await asyncio.to_thread(
                    chess_engine.analyze, board, request.time_limit, request_id
                )
                uci = result["best_move"]
                evaluation = result.get("evaluation")
                depth = result.get("depth", 0)
            else:
                result = await asyncio.to_thread(chess_engine.best_move, board)
                uci = result["best_move"]
                evaluation = result.get("evaluation_cp", result.get("evaluation"))
                depth = result.get("depth", 0)

            move = chess.Move.from_uci(uci)
            if move not in board.legal_moves:
                raise RuntimeError("Die Engine hat einen ungültigen Zug geliefert.")

            return {
                "move": move.uci(),
                "san": board.san(move),
                "evaluation": evaluation,
                "depth": depth,
            }
        except HTTPException:
            raise
        except AnalysisSuperseded:
            raise HTTPException(status_code=409, detail="Der Bot-Zug wurde durch eine neuere Stellung ersetzt.")
        except chess.engine.EngineError:
            raise HTTPException(status_code=503, detail="Stockfish konnte keinen Bot-Zug berechnen.")
        except Exception as error:
            raise HTTPException(status_code=500, detail=f"Fehler beim Bot-Zug: {error}")

    @application.post("/api/popular-move")
    async def popular_move(request: MoveRequest):
        board = create_board(request.moves)
        if board.is_game_over():
            return {"available": False, "message": "Die Partie ist beendet."}

        try:
            response = await asyncio.to_thread(
                requests.get,
                "https://explorer.lichess.org/lichess",
                params={
                    "variant": "standard",
                    "fen": board.fen(),
                    "moves": 10,
                    "topGames": 0,
                    "recentGames": 0,
                },
                headers={
                    "Accept": "application/json",
                    "User-Agent": "ChessBestMove/1.0",
                },
                timeout=15,
            )
            if response.status_code == 401:
                raise HTTPException(status_code=502, detail="Der Lichess-Token ist ungültig oder nicht berechtigt.")
            if response.status_code == 429:
                raise HTTPException(status_code=503, detail="Lichess-Anfragelimit erreicht. Bitte später erneut versuchen.")
            response.raise_for_status()
            moves = response.json().get("moves", [])
            if not moves:
                return {"available": False, "message": "Für diese Stellung wurden keine historischen Zugdaten gefunden."}

            popular = max(moves, key=lambda item: item.get("games", 0))
            move = chess.Move.from_uci(popular["uci"])
            if move not in board.legal_moves:
                raise HTTPException(status_code=502, detail="Lichess hat einen ungültigen Zug geliefert.")
            return {
                "available": True,
                "uci": move.uci(),
                "san": board.san(move),
                "games": popular.get("games", 0),
                "white": popular.get("white", 0),
                "draws": popular.get("draws", 0),
                "black": popular.get("black", 0),
            }
        except HTTPException:
            raise
        except requests.exceptions.HTTPError as error:
            status = error.response.status_code if error.response is not None else "unbekannt"
            raise HTTPException(status_code=502, detail=f"Lichess-Serverfehler (HTTP {status}).")
        except requests.exceptions.RequestException:
            raise HTTPException(status_code=503, detail="Lichess ist momentan nicht erreichbar.")

    return application


app = create_app()
