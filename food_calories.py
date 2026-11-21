"""Estimate meal calories through the configured NVIDIA chat endpoint."""
import json
import os
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from pydantic import BaseModel, ConfigDict, Field, model_validator


PROMPT_PATH = Path(__file__).resolve().with_name("food_calorie_prompt.txt")


class CalorieEstimate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    approximate_total_calories: int | None = Field(ge=0, le=100_000)
    estimated_protein_g: float | None = Field(ge=0, le=25_000, allow_inf_nan=False)
    estimated_carbohydrates_g: float | None = Field(ge=0, le=25_000, allow_inf_nan=False)
    estimated_fat_g: float | None = Field(ge=0, le=25_000, allow_inf_nan=False)
    calorie_estimate_notes: str = Field(min_length=1, max_length=600)

    @model_validator(mode="after")
    def validate_estimated_amounts(self):
        macros = (self.estimated_protein_g, self.estimated_carbohydrates_g, self.estimated_fat_g)
        if any((value is None) != (self.approximate_total_calories is None) for value in macros):
            raise ValueError("Return estimates for calories and all three macros together, or null for all four.")
        return self


class CalorieEstimateUnavailable(Exception):
    """The provider could not produce a usable estimate."""


def estimate_food_calories(food: str) -> CalorieEstimate:
    key = os.getenv("NVIDIA_API_KEY", "").strip()
    model = os.getenv("NVIDIA_MODEL", "").strip()
    url = os.getenv("NVIDIA_INVOKE_URL", "").strip()
    try:
        endpoint = urlsplit(url)
        if not key or not model or endpoint.scheme != "https" or endpoint.hostname != "integrate.api.nvidia.com":
            raise CalorieEstimateUnavailable("NVIDIA settings are missing or invalid.")
        prompt = PROMPT_PATH.read_text(encoding="utf-8")
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": food},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "calorie_estimate", "strict": True, "schema": CalorieEstimate.model_json_schema()},
            },
            "chat_template_kwargs": {"enable_thinking": False},
            "max_tokens": 280,
            "stream": False,
        }
        request = Request(url, data=json.dumps(payload).encode("utf-8"), headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }, method="POST")
        with urlopen(request, timeout=12) as response:
            completion = json.load(response)
        return CalorieEstimate.model_validate_json(completion["choices"][0]["message"]["content"])
    except URLError as error:
        code = getattr(error, "code", None)
        reason = f"NVIDIA returned HTTP {code}." if code is not None else "Could not reach NVIDIA."
        raise CalorieEstimateUnavailable(reason) from None
    except (OSError, KeyError, IndexError, TypeError, ValueError):
        raise CalorieEstimateUnavailable("NVIDIA did not return a usable calorie estimate.") from None
