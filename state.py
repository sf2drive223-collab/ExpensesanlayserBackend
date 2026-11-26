"""Validate expense input before writing it to MongoDB."""
from datetime import date as CalendarDate
from decimal import Decimal
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator


ExpenseAmount = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2, allow_inf_nan=False)]
ExpenseCategory = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class ExpenseInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    item_name: str = Field(min_length=1, max_length=150)
    date: CalendarDate
    category: ExpenseCategory
    comments: str = ""
    amount: ExpenseAmount


class ExpenseUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: CalendarDate | None = None
    amount: ExpenseAmount | None = None
    category: ExpenseCategory | None = None

    @model_validator(mode="after")
    def validate_changes(self):
        if not self.model_fields_set or any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("Provide a date, amount, or category to update. Null values are not allowed.")
        return self


class ExpenseFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_name: list[str] = Field(default_factory=list, max_length=100)
    date: list[CalendarDate] = Field(default_factory=list, max_length=100)
    category: list[str] = Field(default_factory=list, max_length=100)
    comments: list[str] = Field(default_factory=list, max_length=100)
    amount: list[ExpenseAmount] = Field(default_factory=list, max_length=100)


class FoodEntryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    meal_type: Literal["Lunch", "Dinner", "Snacks", "Junk"]
    eaten_at: AwareDatetime
    food: str = Field(min_length=1, max_length=4000)
