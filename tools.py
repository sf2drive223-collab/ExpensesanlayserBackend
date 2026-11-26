"""Core expense persistence logic."""
import csv
from datetime import datetime, timezone
from decimal import Decimal
from io import StringIO
from bson import ObjectId
from bson.decimal128 import Decimal128
from pymongo import ReturnDocument
from food_calories import CalorieEstimate, estimate_food_calories
from state import ExpenseFilters, ExpenseInput, ExpenseUpdate, FoodEntryInput


EXPENSE_FIELDS = ("item_name", "date", "category", "comments", "amount")
EXPENSE_SORT = {"date": -1, "created_at": -1, "_id": -1}


def _numeric_amount(value: Decimal128 | Decimal | int | float) -> Decimal | int | float:
    return value.to_decimal() if isinstance(value, Decimal128) else value


def _expense_queries(year: int | None, month: int | None,
                     column_filters: ExpenseFilters | None) -> tuple[dict, dict]:
    period_query = {}
    if month is not None and year is None:
        raise ValueError("Select a year with the month.")
    if year is not None:
        if not 1 <= year <= 9998 or (month is not None and not 1 <= month <= 12):
            raise ValueError("Invalid year or month.")
        start = f"{year:04d}-{month or 1:02d}-01"
        end_year = year + (month is None or month == 12)
        end_month = 1 if month is None or month == 12 else month + 1
        period_query = {"date": {"$gte": start, "$lt": f"{end_year:04d}-{end_month:02d}-01"}}

    query = period_query.copy()
    filters = column_filters or ExpenseFilters()
    for field in ("item_name", "category", "comments"):
        values = getattr(filters, field)
        if values:
            query[field] = {"$in": values + ([None] if field == "comments" and "" in values else [])}
    if filters.date:
        query["date"] = {
            **period_query.get("date", {}),
            "$in": [value.isoformat() for value in filters.date],
        }
    if filters.amount:
        query["amount"] = {"$in": [Decimal128(value) for value in filters.amount]}
    return period_query, query


def list_expenses(collection, limit: int = 50, offset: int = 0,
                  year: int | None = None, month: int | None = None,
                  column_filters: ExpenseFilters | None = None) -> dict:
    period_query, query = _expense_queries(year, month, column_filters)
    option_facets = {}
    for field in EXPENSE_FIELDS:
        # Exclude this column's selection so users can add values to it.
        # The date range still applies when building date options.
        option_query = {**period_query, **{key: value for key, value in query.items() if key != field}}
        option_value = {"$ifNull": ["$comments", ""]} if field == "comments" else f"${field}"
        option_facets[f"options_{field}"] = [
            {"$match": option_query},
            {"$group": {"_id": None, "values": {"$addToSet": option_value}}},
        ]

    # One aggregation returns the page, totals, and filter options across all pages.
    result = next(iter(collection.aggregate([{"$facet": {
        "items": [
            {"$match": query},
            {"$sort": EXPENSE_SORT},
            {"$skip": offset}, {"$limit": limit + 1},
            {"$project": dict.fromkeys(EXPENSE_FIELDS, 1)},
        ],
        "summary": [
            {"$match": query},
            {"$group": {"_id": None, "total": {"$sum": "$amount"}, "count": {"$sum": 1}}},
        ],
        **option_facets,
        "years": [
            {"$match": {"date": {"$regex": r"^\d{4}-\d{2}-\d{2}$"}}},
            {"$group": {"_id": {"$substrBytes": ["$date", 0, 4]}}},
            {"$sort": {"_id": -1}},
        ],
    }}])), {"items": [], "summary": [], "years": []})
    documents = result["items"]
    items = [
        {
            "id": str(document["_id"]),
            "item_name": document["item_name"],
            "date": document["date"],
            "category": document["category"],
            "comments": document.get("comments", ""),
            "amount": format(_numeric_amount(document["amount"]), ".2f"),
        }
        for document in documents[:limit]
    ]
    summary = result["summary"][0] if result["summary"] else {"total": 0, "count": 0}
    raw_options = {
        field: next(iter(result.get(f"options_{field}", [])), {}).get("values", [])
        for field in EXPENSE_FIELDS
    }
    filter_options = {
        field: sorted(raw_options[field], key=str.casefold)
        for field in EXPENSE_FIELDS if field != "amount"
    }
    amounts = {_numeric_amount(value) for value in raw_options["amount"]}
    filter_options["amount"] = [format(value, ".2f") for value in sorted(amounts)]
    return {
        "items": items, "has_more": len(documents) > limit,
        "total_amount": format(_numeric_amount(summary["total"]), ".2f"),
        "total_count": summary["count"],
        "available_years": [int(entry["_id"]) for entry in result["years"]],
        "filter_options": filter_options,
    }


def _csv_text(value: str) -> str:
    # Keep user-entered text from being evaluated as a spreadsheet formula.
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value


def export_expenses_csv(collection, year: int, month: int,
                        column_filters: ExpenseFilters) -> bytes:
    _, query = _expense_queries(year, month, column_filters)
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("Itemname", "Date", "Category", "comments", "Amount"))
    with collection.find(query, dict.fromkeys(EXPENSE_FIELDS, 1)).sort(list(EXPENSE_SORT.items())) as documents:
        for document in documents:
            writer.writerow((
                _csv_text(document["item_name"]),
                document["date"],
                _csv_text(document["category"]),
                _csv_text(document.get("comments") or ""),
                format(_numeric_amount(document["amount"]), ".2f"),
            ))
    return output.getvalue().encode("utf-8-sig")


def save_expense(collection, expense: ExpenseInput) -> dict:
    document = {
        "item_name": expense.item_name,
        "date": expense.date.isoformat(),
        "category": expense.category,
        "comments": expense.comments,
        "amount": Decimal128(expense.amount),
        "created_at": datetime.now(timezone.utc),
    }
    result = collection.insert_one(document)
    return {"id": str(result.inserted_id), "message": "Expense saved successfully."}


def update_expense(collection, expense_id: ObjectId, expense: ExpenseUpdate) -> bool:
    changes = {}
    if expense.date is not None:
        changes["date"] = expense.date.isoformat()
    if expense.amount is not None:
        changes["amount"] = Decimal128(expense.amount)
    if expense.category is not None:
        changes["category"] = expense.category
    result = collection.update_one({"_id": expense_id}, {"$set": changes})
    return result.matched_count > 0


def save_food_entry(collection, entry: FoodEntryInput, estimate: CalorieEstimate | None = None) -> dict:
    calories = estimate.model_dump() if estimate is not None else {}
    result = collection.insert_one({
        "meal_type": entry.meal_type,
        "eaten_at": entry.eaten_at.astimezone(timezone.utc),
        "food": entry.food,
        "created_at": datetime.now(timezone.utc),
        **calories,
    })
    return {"id": str(result.inserted_id), **calories}


FOOD_ESTIMATE_PROJECTION = dict.fromkeys(CalorieEstimate.model_fields, 1)


def estimate_saved_food_entry(collection, entry_id: ObjectId) -> dict | None:
    calorie_fields = FOOD_ESTIMATE_PROJECTION
    query = {"_id": entry_id}
    entry = collection.find_one(query, {"food": 1, **calorie_fields})
    if entry is None:
        return None
    if calorie_fields.keys() - entry.keys():
        estimate = estimate_food_calories(entry.get("food") or "")
        entry = collection.find_one_and_update(
            {**query, "$or": [{field: {"$exists": False}} for field in calorie_fields]},
            {"$set": estimate.model_dump()},
            projection=calorie_fields,
            return_document=ReturnDocument.AFTER,
        ) or collection.find_one(query, calorie_fields)
    if entry is None:
        return None
    return {field: entry.get(field) for field in calorie_fields}


def list_food_entries(collection) -> list[dict]:
    projection = {"meal_type": 1, "eaten_at": 1, "food": 1, **FOOD_ESTIMATE_PROJECTION}
    entries = []
    for document in collection.find({}, projection).sort([("eaten_at", -1), ("_id", -1)]):
        eaten_at = document.get("eaten_at")
        if isinstance(eaten_at, datetime):
            if eaten_at.tzinfo is None:
                eaten_at = eaten_at.replace(tzinfo=timezone.utc)
            eaten_at = eaten_at.isoformat()
        entries.append({
            "id": str(document["_id"]),
            "meal_type": document.get("meal_type") or "",
            "eaten_at": eaten_at,
            "food": document.get("food") or "",
            "approximate_total_calories": document.get("approximate_total_calories"),
            "calorie_estimate_notes": document.get("calorie_estimate_notes"),
            **{field: document[field] for field in FOOD_ESTIMATE_PROJECTION if field in document},
        })
    return entries
