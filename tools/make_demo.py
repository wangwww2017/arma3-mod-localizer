"""生成一个演示用模组目录，方便不装 Mod 也能试用工具。

运行：
    python tools/make_demo.py
会生成 demo_mod/@A3CN_Demo/addons/a3cn_demo/stringtable.xml
"""
from __future__ import annotations

from pathlib import Path
from xml.sax.saxutils import escape

BASE = Path(__file__).resolve().parent.parent   # 项目根目录
OUT = BASE / "demo_mod" / "@A3CN_Demo" / "addons" / "a3cn_demo"

ENTRIES: list[tuple[str, str]] = [
    ("STR_A3CN_RELOAD", "Reload"),
    ("STR_A3CN_SWITCH", "Switch weapon"),
    ("STR_A3CN_AMMO", "Ammo: %1 / %2"),
    ("STR_A3CN_HP", "Health: %1"),
    ("STR_A3CN_ENEMY_APC", "Enemy APC spotted, range %1 meters"),
    ("STR_A3CN_ENEMY_INF", "Infantry squad, 6 pax, moving north"),
    ("STR_A3CN_VEH_DMG", "Your vehicle is critically damaged"),
    ("STR_A3CN_MAP_HINT", "Press [F3] to open the tactical map<br/>Hold [Left Shift] to sprint"),
    ("STR_A3CN_M4", "M4A1 carbine, 5.56 mm"),
    ("STR_A3CN_AK", "AK-74M rifle, 5.45 mm"),
    ("STR_A3CN_MEDKIT", "Medkit"),
    ("STR_A3CN_TOURNIQUET", "Tourniquet"),
    ("STR_A3CN_MORPHINE", "Morphine auto-injector"),
    ("STR_A3CN_NVG", "Night vision goggles"),
    ("STR_A3CN_RADIO", "Set radio frequency to %1"),
    ("STR_A3CN_FOB", "Establish a forward operating base"),
    ("STR_A3CN_CAS", "Request close air support on grid %1"),
    ("STR_A3CN_HVT", "High value target confirmed"),
    ("STR_A3CN_EXTRACT", "Extraction point marked on your map"),
    ("STR_A3CN_OVERHEAT", "Weapon overheated, let it cool down"),
    ("STR_A3CN_JAM", "Weapon jammed, clear the malfunction"),
    ("STR_A3CN_STANCE", "Change stance"),
    ("STR_A3CN_INVENTORY", "Open inventory"),
    ("STR_A3CN_SQUAD", "Squad management"),
    ("STR_A3CN_ORDER_ATTACK", "Order: engage that target"),
    ("STR_A3CN_ORDER_HOLD", "Order: hold position"),
    ("STR_A3CN_ORDER_REGROUP", "Order: regroup on me"),
    ("STR_A3CN_SUPPLY", "Supply crate delivered"),
    ("STR_A3CN_BUILD", "Build fortification"),
    ("STR_A3CN_REPAIR", "Repair vehicle"),
    ("STR_A3CN_REFUEL", "Refuel at nearest station"),
    ("STR_A3CN_WEATHER", "Weather: overcast, visibility 2 km"),
    ("STR_A3CN_TIME", "Time remaining: %1"),
    ("STR_A3CN_SCORE", "Score: %1 | Kills: %2"),
    ("STR_A3CN_ROUND_END", "Round over, returning to lobby in %1 seconds"),
    ("STR_A3CN_WELCOME", "Welcome to the server, %1"),
    ("STR_A3CN_LOADING", "Loading assets, please wait"),
    ("STR_A3CN_SAVE", "Progress saved"),
    ("STR_A3CN_DRONE", "Deploy reconnaissance drone"),
    ("STR_A3CN_ARTY", "Artillery strike inbound, take cover"),
]

ALREADY = {
    "STR_A3CN_RELOAD": "装填",
    "STR_A3CN_SWITCH": "切换武器",
    "STR_A3CN_MEDKIT": "急救包",
}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<Project name="A3CN Demo">', '    <Package name="A3CN Demo">']
    for key, text in ENTRIES:
        lines.append(f'        <Key ID="{key}">')
        lines.append(f"            <Original>{escape(text)}</Original>")
        lines.append(f"            <English>{escape(text)}</English>")
        if key in ALREADY:
            lines.append(f"            <Chinese>{ALREADY[key]}</Chinese>")
        lines.append("        </Key>")
    lines.append("    </Package>")
    lines.append("</Project>")

    path = OUT / "stringtable.xml"
    path.write_bytes(b"\xef\xbb\xbf" + "\n".join(lines).encode("utf-8"))

    (OUT.parent / "config.cpp").write_text(
        'class CfgPatches\n{\n    class a3cn_demo\n    {\n'
        '        units[] = {};\n        weapons[] = {};\n'
        '        requiredVersion = 2.12;\n        requiredAddons[] = {};\n'
        '    };\n};\n',
        encoding="utf-8",
    )
    print(f"已生成 {len(ENTRIES)} 条词条：{path}")


if __name__ == "__main__":
    main()
