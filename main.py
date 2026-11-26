"""Expense API. Run on port 8001 alongside the trading backend."""
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
from typing import Annotated
from bson import ObjectId
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from pymongo import MongoClient
from pymongo.errors import PyMongoError
from pydantic import ValidationError
from food_calories import CalorieEstimateUnavailable, estimate_food_calories
from state import ExpenseFilters, ExpenseInput, ExpenseUpdate, FoodEntryInput
from tools import estimate_saved_food_entry, export_expenses_csv, list_expenses, list_food_entries, save_expense, save_food_entry, update_expense

BACKEND_ENV_PATH = Path(__file__).resolve().with_name(".env")
ENV_PATH = BACKEND_ENV_PATH.parent.parent / "Expensesanlayser" / ".env"
load_dotenv(ENV_PATH)
load_dotenv(BACKEND_ENV_PATH)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    names = ("MONGODB_URI", "DATABASE_NAME", "EXPENSES_COLLECTION")
    settings = {name: os.getenv(name, "").strip() for name in names}
    missing = [name for name, value in settings.items() if not value]
    if missing:
        raise RuntimeError(
            f"Set {', '.join(missing)} in the hosting environment "
            f"or, for local development, in {ENV_PATH}"
        )
    food_collection = os.getenv("foodanalysis_collection", "").strip() or "FoodAnalysis"
    client = MongoClient(settings["MONGODB_URI"], serverSelectionTimeoutMS=5000, connectTimeoutMS=5000, socketTimeoutMS=10000)
    try:
        client.admin.command("ping")
        database = client[settings["DATABASE_NAME"]]
        app.state.expenses = database[settings["EXPENSES_COLLECTION"]]
        app.state.food_analysis = database[food_collection]
        yield
    finally:
        client.close()


app = FastAPI(title="Expense Analyser API", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in os.getenv("CORS_ORIGINS", "http://localhost:8081,http://localhost:8082").split(",") if origin.strip()],
    allow_methods=["GET", "POST", "PATCH"],
    allow_headers=["Content-Type"],
)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/food-entries", status_code=status.HTTP_201_CREATED)
def add_food_entry(entry: FoodEntryInput, request: Request):
    estimate = None
    try:
        estimate = estimate_food_calories(entry.food)
    except CalorieEstimateUnavailable as error:
        logger.warning("Calorie estimate unavailable for new food entry: %s", error)
    try:
        return save_food_entry(request.app.state.food_analysis, entry, estimate)
    except PyMongoError:
        logger.error("MongoDB food entry write failed.")
        raise HTTPException(status_code=503, detail="Could not confirm the food entry was saved.") from None


@app.post("/food-entries/{entry_id}/calories")
def estimate_food_entry_calories(entry_id: str, request: Request):
    if not ObjectId.is_valid(entry_id):
        raise HTTPException(status_code=422, detail="Invalid food entry ID.")
    try:
        estimate = estimate_saved_food_entry(request.app.state.food_analysis, ObjectId(entry_id))
    except CalorieEstimateUnavailable as error:
        logger.warning("Food calorie estimate unavailable: %s", error)
        raise HTTPException(status_code=503, detail="AI calorie estimates are temporarily unavailable.") from None
    except PyMongoError:
        logger.error("MongoDB food calorie update failed.")
        raise HTTPException(status_code=503, detail="Could not save the calorie estimate.") from None
    if estimate is None:
        raise HTTPException(status_code=404, detail="Food entry not found.")
    return estimate


@app.get("/food-entries")
def get_food_entries(request: Request):
    try:
        return list_food_entries(request.app.state.food_analysis)
    except PyMongoError:
        logger.error("MongoDB food entry read failed.")
        raise HTTPException(status_code=503, detail="Could not load food entries.") from None


@app.post("/expenses", status_code=status.HTTP_201_CREATED)
def add_expense(expense: ExpenseInput, request: Request):
    try:
        return save_expense(request.app.state.expenses, expense)
    except PyMongoError:
        logger.error("MongoDB expense write failed.")
        raise HTTPException(status_code=503, detail="Could not confirm the expense was saved. Check the database before trying again.") from None


def _parse_expense_filters(filters: str | None) -> ExpenseFilters:
    try:
        return ExpenseFilters.model_validate_json(filters) if filters else ExpenseFilters()
    except ValidationError:
        raise HTTPException(status_code=422, detail="Invalid column filters.") from None


@app.get("/expenses")
def get_expenses(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    year: Annotated[int | None, Query(ge=1, le=9998)] = None,
    month: Annotated[int | None, Query(ge=1, le=12)] = None,
    filters: Annotated[str | None, Query(max_length=100000)] = None,
):
    if month is not None and year is None:
        raise HTTPException(status_code=422, detail="Select a year with the month.")
    column_filters = _parse_expense_filters(filters)
    try:
        return list_expenses(request.app.state.expenses, limit=limit, offset=offset, year=year, month=month, column_filters=column_filters)
    except PyMongoError:
        logger.error("MongoDB expense read failed.")
        raise HTTPException(status_code=503, detail="Could not load expenses. Please try again.") from None


@app.get("/expenses/export.csv", response_class=Response, responses={200: {"content": {"text/csv": {}}}})
def download_expenses(
    request: Request,
    year: Annotated[int, Query(ge=1, le=9998)],
    month: Annotated[int, Query(ge=1, le=12)],
    filters: Annotated[str | None, Query(max_length=100000)] = None,
) -> Response:
    column_filters = _parse_expense_filters(filters)
    try:
        content = export_expenses_csv(request.app.state.expenses, year, month, column_filters)
    except PyMongoError:
        logger.error("MongoDB expense export failed.")
        raise HTTPException(status_code=503, detail="Could not export expenses. Please try again.") from None
    return Response(content, media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="expenses-{year:04d}-{month:02d}.csv"',
        "Cache-Control": "private, no-store",
    })


@app.patch("/expenses/{expense_id}", status_code=status.HTTP_204_NO_CONTENT)
def edit_expense(expense_id: str, expense: ExpenseUpdate, request: Request) -> None:
    if not ObjectId.is_valid(expense_id):
        raise HTTPException(status_code=422, detail="Invalid expense ID.")
    try:
        found = update_expense(request.app.state.expenses, ObjectId(expense_id), expense)
    except PyMongoError:
        logger.error("MongoDB expense update failed.")
        raise HTTPException(status_code=503, detail="Could not confirm the expense was updated.") from None
    if not found:
        raise HTTPException(status_code=404, detail="Expense not found.")
