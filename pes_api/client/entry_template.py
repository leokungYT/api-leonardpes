# -*- coding: utf-8 -*-
"""Starter myClub entry payload template for ``gate_CMD_SET_MYCLUB_ENTRY_INFO.php``."""
from __future__ import annotations

from typing import Any, Dict, List

STARTER_PLAYER_IDS: List[tuple[int, int, int]] = [
    # (gameplayer_id, serial_offset, uniform_number)
    (8442123, 10, 1),
    (8446097, 12, 3),
    (8442092, 6, 2),
    (8446214, 15, 4),
    (8442103, 9, 5),
    (8446364, 17, 6),
    (8440914, 1, 7),
    (8442096, 7, 8),
    (8441052, 4, 18),
    (8446885, 23, 10),
    (8446483, 20, 11),
    (8442089, 5, 23),
    (8446166, 14, 15),
    (8446372, 18, 14),
    (8440987, 3, 16),
    (8442097, 8, 19),
    (8446409, 19, 9),
    (8440955, 2, 17),
    (8446150, 13, 21),
    (8446665, 22, 13),
    (8446495, 21, 20),
    (8446311, 16, 22),
    (8443209, 11, 12),
]

STARTER_COACH_ID = 8491151
STARTER_COACH_SERIAL_OFFSET = 1

DEFAULT_FORMATION_11: List[Dict[str, int]] = [
    {"role": 0, "position_x": 3, "position_y": 52},
    {"role": 1, "position_x": 11, "position_y": 64},
    {"role": 1, "position_x": 11, "position_y": 40},
    {"role": 3, "position_x": 13, "position_y": 88},
    {"role": 2, "position_x": 13, "position_y": 16},
    {"role": 4, "position_x": 22, "position_y": 64},
    {"role": 4, "position_x": 22, "position_y": 40},
    {"role": 7, "position_x": 31, "position_y": 88},
    {"role": 6, "position_x": 31, "position_y": 16},
    {"role": 8, "position_x": 32, "position_y": 52},
    {"role": 12, "position_x": 43, "position_y": 52},
]


def _default_formation_slot() -> Dict[str, Any]:
    return {
        "formation_offensive": [dict(x) for x in DEFAULT_FORMATION_11],
        "formation_defensive": [dict(x) for x in DEFAULT_FORMATION_11],
        "team_style": 0,
        "team_tactics": [
            {"value_id": [0, 0], "data": [255, 255]},
            {"value_id": [0, 0], "data": [255, 255]},
        ],
        "is_position_edited": ["NO", "NO"],
        "coach_link_data": [
            {"link_member_Id": 255, "key_member_Id": 255, "is_link_on": "YES"},
            {"link_member_Id": 255, "key_member_Id": 255, "is_link_on": "YES"},
        ],
        "use_multi_formation": "NO",
    }


def build_myclub_entry_payload(
    user_id: int,
    session_id: str,
    auth_code: str,
    rqid: int,
    s_keyword: str = "\x02ZGx][hp",
) -> Dict[str, Any]:
    """Build ``CMD_SET_MYCLUB_ENTRY_INFO`` payload for a newly created ``user_id``."""
    base_serial = int(user_id) * 1_000_000_000
    return {
        "msgid": "CMD_SET_MYCLUB_ENTRY_INFO",
        "rqid": rqid,
        "user_id": int(user_id),
        "session_id": session_id,
        "auth_code": auth_code,
        "my_platform": "ANDROID",
        "s_keyword": s_keyword,
        "base_team": {
            "base_team_id": 1219,
            "base_team_license": "LICENSED",
            "team_name": "Aberdeen FC",
            "team_name_short": "ABE",
        },
        "squad_name": "Game Plan",
        "squad_data": {
            "player_list": [
                {
                    "gameplayer_id": {"id": pid, "serial": base_serial + offset},
                    "uniform_number": uni,
                }
                for pid, offset, uni in STARTER_PLAYER_IDS
            ],
            "coach": [
                {"coach_id": {"id": STARTER_COACH_ID, "serial": base_serial + STARTER_COACH_SERIAL_OFFSET}}
            ],
            "squad_gameplan": {
                "formation": [_default_formation_slot(), _default_formation_slot()],
                "match_plan_settings": {
                    "order": [
                        0, 2, 1, 3, 4, 6, 5, 7, 8, 9, 10, 12, 14, 13, 15,
                        18, 17, 16, 21, 22, 19, 20, 11,
                        255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
                    ],
                    "set_piece_taker": [9, 9, 8, 9, 9, 9],
                    "df_overlap_setplay": [255, 255, 255],
                    "captain": 1,
                    "auto_member_change": 0,
                    "auto_offside_trap": 0,
                    "auto_plan_change": 0,
                    "use_multi_tactics_plan": 0,
                    "auto_attack_level": 0,
                    "member_assisit": 0,
                },
            },
        },
        "check_status": {
            "skip_check_team_name": "YES",
            "skip_check_team_name_short": "YES",
        },
    }
