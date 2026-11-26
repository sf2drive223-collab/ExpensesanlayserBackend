import csv
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from bson import ObjectId
from bson.decimal128 import Decimal128
from fastapi import HTTPException
from pydantic import ValidationError
from pymongo.errors import AutoReconnect

from food_calories import CalorieEstimate, CalorieEstimateUnavailable
from main import add_expense, add_food_entry, download_expenses, edit_expense, estimate_food_entry_calories, get_expenses, get_food_entries
from state import ExpenseFilters, ExpenseInput, ExpenseUpdate, FoodEntryInput
from tools import FOOD_ESTIMATE_PROJECTION, list_expenses


class ExpenseTests(unittest.TestCase):
    def payload(self, **changes):
        return {"item_name": " Lunch ", "date": "2026-11-07", "category": " Food ", "amount": "123.45", **changes}

    def test_food_entry_uses_food_collection_and_preserves_multiline_description(self):
        food_collection, expense_collection = Mock(), Mock()
        food_collection.insert_one.return_value.inserted_id = ObjectId()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            food_analysis=food_collection, expenses=expense_collection,
        )))
        entry = FoodEntryInput(meal_type="Junk", eaten_at="2026-11-19T18:30:00+05:30", food=" Pizza\nChips ")
        estimate = CalorieEstimate(approximate_total_calories=600, estimated_protein_g=12, estimated_carbohydrates_g=75,
                                   estimated_fat_g=28, calorie_estimate_notes="Assumes one serving of each.")
        with patch("main.estimate_food_calories", return_value=estimate) as predict:
            response = add_food_entry(entry, request)
        predict.assert_called_once_with("Pizza\nChips")
        self.assertEqual(response["id"], str(food_collection.insert_one.return_value.inserted_id))
        self.assertEqual(response["approximate_total_calories"], 600)
        document = food_collection.insert_one.call_args.args[0]
        self.assertEqual(document["meal_type"], "Junk")
        self.assertEqual(document["food"], "Pizza\nChips")
        self.assertEqual(document["eaten_at"], datetime(2026, 11, 19, 13, tzinfo=timezone.utc))
        self.assertEqual(document["approximate_total_calories"], 600)
        self.assertEqual(document["estimated_protein_g"], 12)
        self.assertEqual(document["estimated_carbohydrates_g"], 75)
        self.assertEqual(document["estimated_fat_g"], 28)
        expense_collection.insert_one.assert_not_called()

    def test_food_entry_rejects_missing_food_invalid_meals_and_naive_times(self):
        valid = {"meal_type": "Lunch", "eaten_at": "2026-11-19T13:00:00Z", "food": "Rice"}
        for changes in [{"food": " "}, {"meal_type": "Other"}, {"eaten_at": "2026-11-19T18:30:00"}]:
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                FoodEntryInput(**{**valid, **changes})

    def test_list_food_entries_maps_saved_food_and_marks_bson_dates_as_utc(self):
        collection = Mock()
        first, second = ObjectId(), ObjectId()
        cursor = collection.find.return_value
        cursor.sort.return_value = [
            {"_id": first, "meal_type": "Dinner", "eaten_at": datetime(2026, 11, 19, 13), "food": "Rice\nDal", "approximate_total_calories": 350, "calorie_estimate_notes": "One serving.", "estimated_protein_g": 15},
            {"_id": second, "meal_type": "Lunch", "eaten_at": datetime(2026, 11, 18, 7, tzinfo=timezone.utc), "food": "Soup"},
        ]
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(food_analysis=collection)))
        self.assertEqual(get_food_entries(request), [
            {"id": str(first), "meal_type": "Dinner", "eaten_at": "2026-11-19T13:00:00+00:00", "food": "Rice\nDal", "approximate_total_calories": 350, "calorie_estimate_notes": "One serving.", "estimated_protein_g": 15},
            {"id": str(second), "meal_type": "Lunch", "eaten_at": "2026-11-18T07:00:00+00:00", "food": "Soup", "approximate_total_calories": None, "calorie_estimate_notes": None},
        ])
        collection.find.assert_called_once_with({}, {"meal_type": 1, "eaten_at": 1, "food": 1, **FOOD_ESTIMATE_PROJECTION})
        cursor.sort.assert_called_once_with([("eaten_at", -1), ("_id", -1)])

    def test_food_save_survives_provider_failure_and_existing_entries_can_be_estimated(self):
        collection = Mock()
        entry_id = ObjectId()
        collection.insert_one.return_value.inserted_id = entry_id
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(food_analysis=collection)))
        entry = FoodEntryInput(meal_type="Lunch", eaten_at="2026-11-19T13:00:00Z", food="Rice")
        with patch("main.estimate_food_calories", side_effect=CalorieEstimateUnavailable("Unavailable")):
            self.assertEqual(add_food_entry(entry, request), {"id": str(entry_id)})
        self.assertNotIn("approximate_total_calories", collection.insert_one.call_args.args[0])

        estimate = CalorieEstimate(approximate_total_calories=200, estimated_protein_g=4, estimated_carbohydrates_g=45,
                                   estimated_fat_g=0, calorie_estimate_notes="One cup cooked rice.")
        collection.find_one.return_value = {"food": "Rice", "approximate_total_calories": 210, "calorie_estimate_notes": "Cooked rice."}
        collection.find_one_and_update.return_value = estimate.model_dump()
        with patch("tools.estimate_food_calories", return_value=estimate) as predict:
            self.assertEqual(estimate_food_entry_calories(str(entry_id), request), estimate.model_dump())
            collection.find_one.return_value = estimate.model_dump()
            self.assertEqual(estimate_food_entry_calories(str(entry_id), request), estimate.model_dump())
        predict.assert_called_once_with("Rice")
        self.assertIn({"estimated_protein_g": {"$exists": False}}, collection.find_one_and_update.call_args.args[0]["$or"])
        self.assertEqual(collection.find_one_and_update.call_args.args[1], {"$set": estimate.model_dump()})

    def test_save_preserves_exact_amount_and_local_date(self):
        collection = Mock()
        inserted_id = ObjectId()
        collection.insert_one.return_value.inserted_id = inserted_id
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(expenses=collection)))
        response = add_expense(ExpenseInput(**self.payload()), request)
        self.assertEqual(response["id"], str(inserted_id))
        document = collection.insert_one.call_args.args[0]
        self.assertEqual(document["amount"].to_decimal(), Decimal("123.45"))
        self.assertEqual(document["date"], "2026-11-07")
        self.assertEqual(document["item_name"], "Lunch")
        self.assertEqual(document["category"], "Food")
        self.assertIsNotNone(document["created_at"].tzinfo)
        collection.insert_one.assert_called_once()

    def test_invalid_expenses_are_rejected(self):
        for changes in [
            {"item_name": "  "}, {"category": "  "},
            {"amount": "0"}, {"amount": "-1"}, {"amount": "1.234"},
            {"amount": "NaN"}, {"amount": "Infinity"}, {"amount": "not a number"},
            {"amount": "10000000000.00"}, {"date": "2026-02-30"},
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                ExpenseInput(**self.payload(**changes))

    def test_comments_are_optional_and_saved_with_multiple_lines(self):
        self.assertEqual(ExpenseInput(**self.payload()).comments, "")
        note = "Lunch with family\nPaid by card — café"
        collection = Mock()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(expenses=collection)))
        add_expense(ExpenseInput(**self.payload(comments=note)), request)
        self.assertEqual(collection.insert_one.call_args.args[0]["comments"], note)

    def test_database_failure_does_not_report_success_or_leak_details(self):
        collection = Mock()
        collection.insert_one.side_effect = AutoReconnect("private connection details")
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(expenses=collection)))
        with self.assertRaises(HTTPException) as error:
            add_expense(ExpenseInput(**self.payload()), request)
        self.assertEqual(error.exception.status_code, 503)
        self.assertNotIn("private", error.exception.detail)

    def test_edit_updates_only_supplied_fields_and_accepts_unchanged_values(self):
        expense_id = ObjectId()
        for payload, fields in [
            ({"date": "2024-02-29"}, {"date": "2024-02-29"}),
            ({"amount": "15.40"}, {"amount": Decimal128("15.40")}),
            ({"category": "  Essential Expenses  "}, {"category": "Essential Expenses"}),
            ({"date": "2026-12-01", "amount": "0.10"}, {"date": "2026-12-01", "amount": Decimal128("0.10")}),
            ({"amount": "0.10", "category": "Food"}, {"amount": Decimal128("0.10"), "category": "Food"}),
        ]:
            with self.subTest(payload=payload):
                collection = Mock()
                collection.update_one.return_value = SimpleNamespace(matched_count=1, modified_count=0)
                request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(expenses=collection)))
                self.assertIsNone(edit_expense(str(expense_id), ExpenseUpdate(**payload), request))
                collection.update_one.assert_called_once_with({"_id": expense_id}, {"$set": fields})

    def test_edit_rejects_invalid_updates(self):
        for payload in [
            {}, {"date": None}, {"date": "2026-02-29"},
            {"amount": "0"}, {"amount": "1.234"}, {"amount": "Infinity"},
            {"category": None}, {"category": "   "}, {"category": "a" * 81},
            {"amount": "1", "comments": "unsupported"},
        ]:
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                ExpenseUpdate(**payload)

    def test_edit_handles_invalid_ids_missing_rows_and_database_failure(self):
        collection = Mock()
        collection.update_one.return_value.matched_count = 0
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(expenses=collection)))
        changes = ExpenseUpdate(amount="10.00")
        with self.assertRaises(HTTPException) as error:
            edit_expense("invalid", changes, request)
        self.assertEqual(error.exception.status_code, 422)
        collection.update_one.assert_not_called()

        expense_id = str(ObjectId())
        with self.assertRaises(HTTPException) as error:
            edit_expense(expense_id, changes, request)
        self.assertEqual(error.exception.status_code, 404)

        collection.update_one.side_effect = AutoReconnect("private connection details")
        with self.assertRaises(HTTPException) as error:
            edit_expense(expense_id, changes, request)
        self.assertEqual(error.exception.status_code, 503)
        self.assertNotIn("private", error.exception.detail)

    def test_list_serializes_amounts_and_indicates_more_records(self):
        documents = [
            {"_id": ObjectId(), "item_name": "Lunch", "category": "Food", "date": "2026-11-08", "amount": Decimal128("0.10")},
            {"_id": ObjectId(), "item_name": "Bus", "category": "Travel", "date": "2026-11-07", "amount": Decimal128("25")},
        ]
        collection = Mock()
        collection.aggregate.return_value = [{"items": documents, "summary": [{"total": Decimal128("25.10"), "count": 2}], "years": [{"_id": "2026"}]}]
        page = list_expenses(collection, limit=1, offset=10)
        self.assertTrue(page["has_more"])
        self.assertEqual(len(page["items"]), 1)
        self.assertEqual(page["items"][0]["amount"], "0.10")
        self.assertEqual(page["items"][0]["id"], str(documents[0]["_id"]))
        self.assertEqual(page["items"][0]["date"], "2026-11-08")
        self.assertEqual(page["items"][0]["comments"], "")
        self.assertEqual(page["total_amount"], "25.10")
        self.assertEqual(page["total_count"], 2)
        self.assertEqual(page["available_years"], [2026])
        facet = collection.aggregate.call_args.args[0][0]["$facet"]
        self.assertIn({"$skip": 10}, facet["items"])
        self.assertIn({"$limit": 2}, facet["items"])
        self.assertNotIn({"$limit": 2}, facet["summary"])

    def test_list_empty_collection(self):
        collection = Mock()
        collection.aggregate.return_value = [{"items": [], "summary": [], "years": []}]
        self.assertEqual(list_expenses(collection), {"items": [], "has_more": False, "total_amount": "0.00", "total_count": 0, "available_years": [], "filter_options": {"item_name": [], "date": [], "category": [], "comments": [], "amount": []}})

    def test_list_last_page_formats_whole_amount(self):
        collection = Mock()
        documents = [
            {"_id": ObjectId(), "item_name": "Bus", "category": "Travel", "comments": "Return journey", "date": "2026-11-07", "amount": Decimal128("25")},
        ]
        collection.aggregate.return_value = [{"items": documents, "summary": [{"total": Decimal128("25"), "count": 1}], "years": [{"_id": "2026"}]}]
        page = list_expenses(collection, limit=50)
        self.assertFalse(page["has_more"])
        self.assertEqual(page["items"][0]["amount"], "25.00")
        self.assertEqual(page["items"][0]["comments"], "Return journey")

    def test_list_database_failure_does_not_leak_details(self):
        collection = Mock()
        collection.aggregate.side_effect = AutoReconnect("private connection details")
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(expenses=collection)))
        with self.assertRaises(HTTPException) as error:
            get_expenses(request, limit=50, offset=0)
        self.assertEqual(error.exception.status_code, 503)
        self.assertNotIn("private", error.exception.detail)

    def test_month_filters_include_leap_day_and_handle_december(self):
        for year, month, start, end in [
            (2024, 2, "2024-02-01", "2024-03-01"),
            (2026, 12, "2026-12-01", "2027-01-01"),
            (2026, 1, "2026-01-01", "2026-02-01"),
        ]:
            with self.subTest(year=year, month=month):
                collection = Mock()
                collection.aggregate.return_value = [{"items": [], "summary": [], "years": []}]
                list_expenses(collection, year=year, month=month)
                facet = collection.aggregate.call_args.args[0][0]["$facet"]
                expected = {"$match": {"date": {"$gte": start, "$lt": end}}}
                self.assertEqual(facet["items"][0], expected)
                self.assertEqual(facet["summary"][0], expected)

    def test_month_requires_year_and_rejects_invalid_period(self):
        for year, month in [(None, 2), (2026, 0), (2026, 13), (0, 1)]:
            with self.subTest(year=year, month=month), self.assertRaises(ValueError):
                list_expenses(Mock(), year=year, month=month)
        with self.assertRaises(HTTPException) as error:
            get_expenses(SimpleNamespace(), limit=50, offset=0, year=None, month=1)
        self.assertEqual(error.exception.status_code, 422)

    def test_column_filters_combine_and_totals_use_identical_match(self):
        collection = Mock()
        collection.aggregate.return_value = [{"items": [], "summary": [], "years": []}]
        filters = ExpenseFilters(item_name=["Lunch", "Dinner"], date=["2026-11-08"], category=["Food"], comments=[""], amount=["123.45"])
        list_expenses(collection, year=2026, month=11, column_filters=filters)
        facet = collection.aggregate.call_args.args[0][0]["$facet"]
        query = facet["items"][0]["$match"]
        self.assertEqual(query["date"], {"$gte": "2026-11-01", "$lt": "2026-12-01", "$in": ["2026-11-08"]})
        self.assertEqual(query["item_name"], {"$in": ["Lunch", "Dinner"]})
        self.assertEqual(query["category"], {"$in": ["Food"]})
        self.assertEqual(query["comments"], {"$in": ["", None]})
        self.assertEqual(query["amount"]["$in"][0].to_decimal(), Decimal("123.45"))
        self.assertEqual(facet["summary"][0], facet["items"][0])
        for field in ("item_name", "date", "category", "comments", "amount"):
            with self.subTest(field=field):
                expected = {key: value for key, value in query.items() if key != field}
                if field == "date":
                    expected["date"] = {"$gte": "2026-11-01", "$lt": "2026-12-01"}
                self.assertEqual(facet[f"options_{field}"][0], {"$match": expected})

    def test_filter_options_cover_all_matching_pages_and_format_amounts(self):
        collection = Mock()
        collection.aggregate.return_value = [{
            "items": [], "summary": [], "years": [],
            "options_item_name": [{"values": ["snacks", "Lunch"]}],
            "options_date": [{"values": ["2026-11-08"]}],
            "options_category": [{"values": ["Food"]}],
            "options_comments": [{"values": ["", "Work"]}],
            "options_amount": [{"values": [Decimal128("100"), Decimal128("2.5")]}],
        }]
        filters = ExpenseFilters(category=["Food"])
        page = list_expenses(collection, limit=1, offset=50, year=2026, month=11, column_filters=filters)
        self.assertEqual(page["filter_options"]["amount"], ["2.50", "100.00"])
        self.assertEqual(page["filter_options"]["item_name"], ["Lunch", "snacks"])
        self.assertEqual(page["filter_options"]["comments"], ["", "Work"])
        facet = collection.aggregate.call_args.args[0][0]["$facet"]
        for name, stages in facet.items():
            if name.startswith("options_"):
                self.assertFalse(any("$limit" in stage or "$skip" in stage for stage in stages))

    def test_invalid_filter_values_are_rejected(self):
        for payload in [{"date": ["2026-02-30"]}, {"amount": ["NaN"]}, {"amount": ["1.234"]}, {"other": ["bad"]}]:
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                ExpenseFilters(**payload)
        with self.assertRaises(HTTPException) as error:
            get_expenses(SimpleNamespace(), limit=50, offset=0, filters='{"amount":["bad"]}')
        self.assertEqual(error.exception.status_code, 422)

    def test_csv_download_uses_column_filters_and_escapes_text(self):
        collection = Mock()
        cursor = MagicMock()
        collection.find.return_value = cursor
        cursor.sort.return_value = cursor
        note = 'Café, "takeaway"\nSecond line'
        cursor.__enter__.return_value = [
            {"item_name": "Lunch", "date": "2026-11-08", "category": "Food", "comments": note, "amount": Decimal128("15.4")},
            {"item_name": "@Shop", "date": "2026-11-07", "category": "Food", "amount": 25},
        ]
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(expenses=collection)))
        response = download_expenses(request, year=2026, month=11, filters='{"category":["Food"]}')
        self.assertEqual(response.headers["content-type"], "text/csv; charset=utf-8")
        self.assertEqual(response.headers["content-disposition"], 'attachment; filename="expenses-2026-11.csv"')
        rows = list(csv.reader(StringIO(response.body.decode("utf-8-sig"), newline="")))
        self.assertEqual(rows, [
            ["Itemname", "Date", "Category", "comments", "Amount"],
            ["Lunch", "2026-11-08", "Food", note, "15.40"],
            ["'@Shop", "2026-11-07", "Food", "", "25.00"],
        ])
        self.assertEqual(collection.find.call_args.args[0], {
            "date": {"$gte": "2026-11-01", "$lt": "2026-12-01"},
            "category": {"$in": ["Food"]},
        })
        cursor.sort.assert_called_once_with([("date", -1), ("created_at", -1), ("_id", -1)])


if __name__ == "__main__":
    unittest.main()
