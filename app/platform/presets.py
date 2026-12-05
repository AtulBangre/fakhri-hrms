"""Multi-industry SaaS onboarding presets for Services, Factory/Production, and School tenants."""

from __future__ import annotations

from typing import Any

INDUSTRY_PRESETS: dict[str, dict[str, Any]] = {
    "generic": {
        "label": "General / Standard Office",
        "settings": {},
        "shifts": [],
    },
    "services": {
        "label": "Services / IT / Agency",
        "settings": {
            "shift_start": "09:30",
            "shift_end": "18:30",
            "late_grace_minutes": "15",
            "week_off_days": "5,6",
            "payroll_basis_days": "calendar",
            "statutory_deductions_enabled": "yes",
            "overtime_enabled": "no",
        },
        "shifts": [
            {"name": "Standard Office", "start_time": "09:30", "end_time": "18:30", "grace_minutes": 15, "half_day_minutes": 240, "is_default": 1},
        ],
    },
    "factory": {
        "label": "Factory / Production / Manufacturing",
        "settings": {
            "shift_start": "09:00",
            "shift_end": "18:00",
            "late_grace_minutes": "10",
            "week_off_days": "6",
            "payroll_basis_days": "26",
            "statutory_deductions_enabled": "yes",
            "overtime_enabled": "yes",
            "overtime_rate_multiplier": "1.5",
        },
        "shifts": [
            {"name": "General", "start_time": "09:00", "end_time": "18:00", "grace_minutes": 10, "half_day_minutes": 240, "is_default": 1},
            {"name": "Morning", "start_time": "06:00", "end_time": "14:00", "grace_minutes": 10, "half_day_minutes": 240, "is_default": 0},
            {"name": "Afternoon", "start_time": "14:00", "end_time": "22:00", "grace_minutes": 10, "half_day_minutes": 240, "is_default": 0},
            {"name": "Night", "start_time": "22:00", "end_time": "06:00", "grace_minutes": 10, "half_day_minutes": 240, "is_default": 0},
        ],
    },
    "school": {
        "label": "School / College / Coaching",
        "settings": {
            "shift_start": "08:00",
            "shift_end": "14:30",
            "late_grace_minutes": "10",
            "week_off_days": "6",
            "payroll_basis_days": "calendar",
            "leave_carry_forward_cycle": "academic_year",
            "statutory_deductions_enabled": "yes",
            "overtime_enabled": "no",
        },
        "shifts": [
            {"name": "Teaching Shift", "start_time": "08:00", "end_time": "14:30", "grace_minutes": 10, "half_day_minutes": 195, "is_default": 1},
            {"name": "Admin Shift", "start_time": "08:30", "end_time": "16:30", "grace_minutes": 15, "half_day_minutes": 240, "is_default": 0},
        ],
    },
}


def get_industry_preset(key: str | None) -> dict[str, Any]:
    clean = (key or "generic").strip().lower()
    return INDUSTRY_PRESETS.get(clean, INDUSTRY_PRESETS["generic"])
