"""Wording for the narrator: Japanese names and ずんだもん lines for each kind of event.

Names come from the small tables here first, then from the game's own Japanese locale file
(the server cannot translate over RCON, but the client ships the strings), then the raw name.
"""
import random
import re

from .paths import RUNTIME

LOCALE = RUNTIME / "client" / "data" / "base" / "locale" / "ja" / "base.cfg"

# Plans: short name for the HUD and lines, and why it is being built.
PLANS = {
    "iron-1": ("鉄の採掘と製錬", "鉄板はすべての材料のもとなのだ。"),
    "iron-2": ("鉄の製錬 第2列", "掘った鉄鉱石をぜんぶ鉄板にするためなのだ。"),
    "coal-1": ("石炭の採掘", "炉と発電所の燃料にするのだ。"),
    "copper-1": ("銅の採掘と製錬", "銅線と基板には銅板がいるのだ。"),
    "power-2": ("第2発電所", "工場を広げると電気が足りなくなるからなのだ。"),
    "factory": ("メインバス", "歯車や基板、サイエンスパックを自動で作る工場の背骨なのだ。"),
    "red-science": ("赤パック工房", "研究には赤いサイエンスパックがいるのだ。"),
    "oil-refinery": ("石油精製所", "プラスチックと硫黄は原油から作るのだ。"),
    "defense-1-ne": ("北東の防衛線", "北東の巣から来るバイターを止めるのだ。"),
    "defense-2-factory": ("工場東の防衛線", "工場の東側をタレットで守るのだ。"),
    "defense-3-west": ("西の防衛線", "鉄の採掘場を西の巣から守るのだ。"),
    "defense-4-south": ("発電所の防衛線", "発電所がやられると全部止まってしまうのだ。"),
    "defense-nest-ne": ("北東の巣の攻略", "巣をなくせば襲撃が減るのだ。"),
    "defense-0-iron": ("鉄鉱山の緊急タレット", "襲われている鉄鉱山をすぐ守るのだ。"),
    "defense-0-power": ("発電所の緊急タレット", "発電所が止まると工場全部が止まるのだ。"),
    "defense-5-nw": ("北西の防衛線", "北へ伸びる工場の列を守るのだ。"),
    "defense-5-piercing": ("貫通弾の工房", "硬いバイターには貫通弾が効くのだ。"),
    "iron-first": ("鉄板の緊急補給", "建設チームの鉄板が切れないようにするのだ。"),
    "power-3": ("発電所の増設", "工場が大きくなって電気が足りなくなるからなのだ。"),
    "power-4": ("発電所の増設 第3期", "これからの研究と工場には電気がもっといるのだ。"),
    "power-5": ("第2発電所 B棟", "石炭ベルトの横に、もうひとつ発電所を建てるのだ。"),
    "radar-1": ("レーダー網", "まわりを見張って、襲撃に早く気づけるのだ。"),
    "steel-1": ("鋼材の炉", "鋼材は青パックや丈夫な設備の材料なのだ。"),
    "steel-2": ("鋼材の炉 第2列", "鋼材をもっと作るのだ。"),
    "brick-1": ("石レンガの炉", "石レンガは炉や防壁、ロケットサイロの材料なのだ。"),
    "mine-stone-1": ("石の採掘場", "石はレンガと炉の材料なのだ。"),
    "mine-iron-3": ("鉄の採掘場 第3区", "鉄板がもっともっといるのだ。"),
    "mine-iron-4": ("鉄の採掘場 第4区", "鉄板がもっともっといるのだ。"),
    "mine-copper-2": ("銅の採掘場 第2区", "基板には銅線がたくさんいるのだ。"),
    "oil-water": ("精製所への水道", "石油の精製には水がいるのだ。"),
    "oil-chemistry": ("化学プラント", "プラスチックと硫黄を作るのだ。"),
    "oil-advanced": ("新しい石油精製", "原油をむだなく使えるようにするのだ。"),
    "oil-east": ("東の油田", "原油をもっとくみ上げるのだ。"),
    "oil-west": ("西の油田", "原油をもっとくみ上げるのだ。"),
    "blue-labs": ("研究所の青パック用ベルト", "研究所に青パックを届けるのだ。"),
    "blue-pipe": ("パイプ工房", "エンジンの材料のパイプを作るのだ。"),
    "blue-cable": ("銅線工房", "発展基板には銅線がいるのだ。"),
    "blue-engine": ("エンジン工房", "青パックにはエンジンがいるのだ。"),
    "blue-circuit": ("発展基板の工房", "青パックとモジュールの材料なのだ。"),
    "blue-pack": ("青パック工房", "青パックで研究がどんどん進むのだ。"),
    "purple-circuits": ("基板の大工房", "紫パックとロケットに基板がたくさんいるのだ。"),
    "purple-labs": ("研究所の紫パック用ベルト", "研究所に紫パックを届けるのだ。"),
    "purple-pack": ("紫パック工房", "紫パックはロケットへの大事な一歩なのだ。"),
    "yellow-chem": ("硫酸と電池の工房", "黄パックの材料を作るのだ。"),
    "yellow-lds": ("軽量化素材の工房", "ロケットの外側になる素材なのだ。"),
    "yellow-pack": ("黄パック工房", "黄パックでロケットサイロの研究ができるのだ。"),
    "late2-labs": ("新しい研究所", "研究所を増やして研究を速くするのだ。"),
    "late2-military": ("軍事パック工房", "軍事パックで強い武器の研究ができるのだ。"),
    "rocket-smelt": ("ロケット用の製錬所", "ロケットの部品には板がたくさんいるのだ。"),
    "rocket-oil": ("ロケット用の石油精製", "ロケット燃料とプラスチックを作るのだ。"),
    "rocket-rows": ("ロケット部品の工房", "ロケットの部品を作る工場なのだ。"),
    "rocket-kit": ("ロケットサイロの材料", "サイロそのものの材料を作るのだ。"),
    "rocket-silo": ("ロケットサイロ", "ここからロケットを打ち上げるのだ！"),
    "rocket-satellite": ("人工衛星の工房", "ロケットに載せる衛星を作るのだ。"),
    "rocket-pad": ("着陸パッド", "宇宙からの荷物がここに届くのだ。"),
    "rocket-water": ("ロケット区画の水道", "精製には水がいるのだ。"),
    "rocket-crude": ("ロケット区画の原油パイプ", "東の油田から原油を運ぶのだ。"),
}
PLAN_KINDS = [("defense-auto", "緊急タレット"), ("defense-g", "見張りのタレット"), ("defense", "防衛線"),
              ("iron", "鉄のライン"), ("copper", "銅のライン"), ("coal", "石炭のライン"),
              ("power", "発電所"), ("oil", "石油の設備"), ("rocket", "ロケットの設備"), ("radar", "レーダー"),
              ("science", "サイエンス工房"), ("mine", "採掘場"), ("factory", "工場")]

ITEMS = {
    "automation-science-pack": "赤パック", "logistic-science-pack": "緑パック",
    "military-science-pack": "軍事パック", "chemical-science-pack": "青パック",
    "production-science-pack": "紫パック", "utility-science-pack": "黄パック",
    "iron-plate": "鉄板", "copper-plate": "銅板", "steel-plate": "鋼材", "iron-gear-wheel": "歯車",
    "copper-cable": "銅線", "electronic-circuit": "電子基板", "advanced-circuit": "発展基板",
    "processing-unit": "制御基板", "engine-unit": "エンジンユニット", "electric-engine-unit": "電気エンジン",
    "plastic-bar": "プラスチック", "sulfur": "硫黄", "battery": "電池", "crude-oil": "原油",
    "petroleum-gas": "プロパンガス", "low-density-structure": "軽量化素材", "rocket-fuel": "ロケット燃料",
    "rocket-part": "ロケットの部品", "flying-robot-frame": "飛行ロボットの骨組み", "lubricant": "潤滑油",
    "solid-fuel": "固形燃料", "sulfuric-acid": "硫酸", "stone-brick": "石レンガ", "firearm-magazine": "弾薬",
    "piercing-rounds-magazine": "貫通弾", "inserter": "インサータ", "transport-belt": "ベルト",
    "productivity-module": "生産性モジュール", "speed-module": "スピードモジュール", "rocket-silo": "ロケットサイロ",
    "satellite": "人工衛星", "space-science-pack": "宇宙サイエンスパック", "radar": "レーダー", "gun-turret": "ガンタレット",
}
PACK_COLOURS = {"automation-science-pack": "赤", "logistic-science-pack": "緑", "military-science-pack": "軍",
                "chemical-science-pack": "青", "production-science-pack": "紫", "utility-science-pack": "黄"}
# Items whose first production is worth a line, and what they are for.
NOTABLE = {
    "logistic-science-pack": "これで研究の幅がぐっと広がるのだ。",
    "military-science-pack": "タレットの研究に使うのだ。",
    "chemical-science-pack": "青パックは石油から作る、中盤の主役なのだ。",
    "production-science-pack": "紫パックまで来たのだ。ロケットが見えてきたのだ。",
    "utility-science-pack": "黄パックなのだ。あとはロケットサイロの研究なのだ。",
    "electronic-circuit": "基板はほとんどの機械に使うのだ。",
    "steel-plate": "鋼材は丈夫な設備の材料になるのだ。",
    "engine-unit": "石油を掘る機械や乗り物に使うのだ。",
    "crude-oil": "ついに石油が出たのだ。プラスチックと硫黄が作れるのだ。",
    "petroleum-gas": "ガスからプラスチックと硫黄を作るのだ。",
    "plastic-bar": "発展基板の材料なのだ。",
    "sulfur": "硫酸と青パックに使うのだ。",
    "advanced-circuit": "赤い基板なのだ。青パックとモジュールの材料なのだ。",
    "battery": "蓄電池と黄パックに使うのだ。",
    "processing-unit": "青い基板なのだ。ロケットに千個もいるのだ。",
    "electric-engine-unit": "ロボットと黄パックの材料なのだ。",
    "low-density-structure": "ロケットの外側になる素材なのだ。",
    "rocket-fuel": "ロケットを飛ばす燃料なのだ。",
    "rocket-part": "ロケットの組み立てが始まったのだ。100個そろえば打ち上げなのだ！",
    "satellite": "ロケットに載せて宇宙へ送るのだ。",
    "space-science-pack": "宇宙から届く研究材料なのだ。",
    "military-science-pack": "タレットや武器の研究に使うのだ。",
}
# What a finished technology gives, in plain words.
TECHS = {
    "automation": "組立機が使えるようになったのだ。手作業はおしまいなのだ。",
    "logistics": "地下ベルトと分配器が使えるようになったのだ。",
    "logistic-science-pack": "緑パックが作れるようになったのだ。",
    "electronics": "電子基板の時代なのだ。",
    "steel-processing": "鉄板から鋼材が作れるようになったのだ。",
    "electric-mining-drill": "電気で動く採掘機が使えるようになったのだ。石炭を運ばなくていいのだ。",
    "military": "サブマシンガンが使えるようになったのだ。",
    "military-2": "貫通弾が作れるようになったのだ。硬いバイターにも効くのだ。",
    "gun-turret": "ガンタレットで拠点を守れるようになったのだ。",
    "stone-wall": "防壁が作れるようになったのだ。",
    "engine": "エンジンユニットが作れるようになったのだ。石油を掘る機械に使うのだ。",
    "fluid-handling": "タンクとポンプで液体を扱えるようになったのだ。",
    "oil-gathering": "油井で原油をくみ上げられるようになったのだ。",
    "oil-processing": "精製所と化学プラントが建てられるようになったのだ。",
    "sulfur-processing": "硫黄と硫酸が作れるようになったのだ。",
    "plastics": "プラスチックが作れるようになったのだ。",
    "advanced-circuit": "発展基板が作れるようになったのだ。",
    "chemical-science-pack": "青パックが作れるようになったのだ。",
    "advanced-material-processing": "鋼鉄の炉が使えるようになったのだ。製錬が2倍速いのだ。",
    "advanced-material-processing-2": "電気炉が使えるようになったのだ。石炭がいらなくなるのだ。",
    "modules": "機械にモジュールを入れられるようになったのだ。",
    "productivity-module": "生産性モジュールが作れるようになったのだ。同じ材料で多く作れるのだ。",
    "speed-module": "スピードモジュールが作れるようになったのだ。",
    "logistics-2": "速いベルトが使えるようになったのだ。運べる量が2倍なのだ。",
    "railway": "線路と機関車が作れるようになったのだ。",
    "battery": "電池が作れるようになったのだ。",
    "flammables": "燃料の扱い方がわかったのだ。ロケット燃料への一歩なのだ。",
    "electric-energy-distribution-1": "大きな電柱が使えるようになったのだ。遠くまで電気を送れるのだ。",
    "electric-energy-accumulators": "蓄電池が作れるようになったのだ。",
    "concrete": "コンクリートが作れるようになったのだ。ロケットサイロの材料なのだ。",
    "solar-energy": "ソーラーパネルが作れるようになったのだ。",
    "production-science-pack": "紫パックが作れるようになったのだ。",
    "advanced-oil-processing": "重油や軽油を分解して、むだなく使えるようになったのだ。",
    "lubricant": "潤滑油が作れるようになったのだ。",
    "electric-engine": "電気エンジンが作れるようになったのだ。",
    "robotics": "飛行ロボットの骨組みが作れるようになったのだ。",
    "processing-unit": "制御基板が作れるようになったのだ。ロケットの頭脳なのだ。",
    "low-density-structure": "軽量化素材が作れるようになったのだ。ロケットの外側なのだ。",
    "utility-science-pack": "黄パックが作れるようになったのだ。",
    "productivity-module-2": "生産性モジュール2が作れるようになったのだ。",
    "speed-module-2": "スピードモジュール2が作れるようになったのだ。",
    "rocket-fuel": "ロケット燃料が作れるようになったのだ。",
    "productivity-module-3": "生産性モジュール3が作れるようになったのだ。ロケットの材料を節約できるのだ。",
    "speed-module-3": "スピードモジュール3が作れるようになったのだ。",
    "rocket-silo": "ついにロケットサイロが建てられるのだ！あとは部品を100個作って打ち上げるだけなのだ！",
    "toolbelt": "作業員がもっとたくさん持てるようになったのだ。",
    "steel-axe": "作業員の手掘りが速くなったのだ。",
    "repair-pack": "こわれた設備を修理できるようになったのだ。",
    "fast-inserter": "速いインサータが使えるようになったのだ。",
    "construction-robotics": "建設ロボットが使えるようになったのだ。",
}
TECH_FAMILIES = {
    "physical-projectile-damage": "タレットの弾の威力が上がったのだ。",
    "weapon-shooting-speed": "タレットの連射が速くなったのだ。",
    "mining-productivity": "採掘機から取れる鉱石が1割増えたのだ。",
    "research-speed": "研究所の研究が速くなったのだ。",
    "stronger-explosives": "爆発物の威力が上がったのだ。",
    "inserter-capacity-bonus": "インサータが一度に運べる数が増えたのだ。",
}

_locale = None


def _game_names():
    """{section: {key: Japanese name}} from the game's locale file; {} when it cannot be read."""
    global _locale
    if _locale is None:
        _locale = {}
        try:
            section = None
            for raw in LOCALE.read_text(encoding="utf-8").splitlines():
                if raw.startswith("[") and raw.rstrip().endswith("]"):
                    section = _locale.setdefault(raw.strip()[1:-1], {})
                elif section is not None and "=" in raw and not raw.startswith((";", "#")):
                    key, _, value = raw.partition("=")
                    section[key.strip()] = value.strip()
        except OSError:
            _locale = {}
    return _locale


def _lookup(name, sections):
    for section in sections:
        value = _game_names().get(section, {}).get(name)
        if value and "__" not in value:
            return value
    return None


def item_name(name):
    return ITEMS.get(name) or _lookup(name, ("item-name", "entity-name", "fluid-name", "recipe-name")) or name


def tech_name(name):
    found = _lookup(name, ("technology-name",))
    if found:
        return found
    m = re.fullmatch(r"(.+)-(\d+)", name)  # levels share one string: "mining-productivity-2"
    if m:
        base = _lookup(m[1], ("technology-name",))
        if base:
            return f"{base} {m[2]}"
    return item_name(name)


def plan_name(name):
    if name in PLANS:
        return PLANS[name][0]
    for prefix, label in EXTRA_KINDS + list(PLAN_KINDS):
        if name.startswith(prefix):
            return label
    return "新しい設備"   # never read a raw plan id aloud


EXTRA_KINDS = [("x-iron", "鉄の採掘場"), ("x-copper", "銅の採掘場"), ("x-coal", "石炭の運搬路"), ("x-radar", "レーダー"),
               ("x-chain", "前哨地の採掘場"), ("x-east", "東の鉄の取り出し口"), ("returns", "返却チェスト"),
               ("v2-cell", "新しい工場ブロック"), ("robots", "ロボポート網"), ("mall", "建設資材の工房"),
               ("fix-", "修理"), ("power2", "発電所"), ("power-tie", "電線"), ("defense-site", "防衛線")]


def plan_why(name):
    return PLANS.get(name, ("", ""))[1]


def _listing(items, limit=3):
    names = []
    for item in items:
        ja = item_name(item)
        if ja not in names:
            names.append(ja)
    if len(names) > limit:
        return "、".join(names[:limit]) + "など"
    return "と".join(names) if len(names) <= 2 else "、".join(names)


def tech_gives(tech, unlocks):
    if tech in TECHS:
        return TECHS[tech]
    family = re.sub(r"-\d+$", "", tech)
    if family in TECH_FAMILIES:
        return TECH_FAMILIES[family]
    if unlocks:
        return f"{_listing(unlocks)}が作れるようになったのだ。"
    return "工場の性能が上がったのだ。"


def _n(value):
    """A number for speech: no decimals unless it is small."""
    return f"{value:.1f}".rstrip("0").rstrip(".") if value < 10 else f"{value:.0f}"


def _mw(kw):
    return f"{kw / 1000:.1f}"


def _research_done(d):
    tech, gives = tech_name(d["tech"]), tech_gives(d["tech"], d.get("unlocks") or [])
    after = f"次は「{tech_name(d['next'])}」を研究するのだ。" if d.get("next") else ""
    return [f"「{tech}」の研究が終わったのだ！{gives}{after}",
            f"研究完了なのだ！「{tech}」で、{gives}{after}",
            f"研究がひとつ進んだのだ。「{tech}」なのだ。{gives}{after}"]


def _research_started(d):
    tech = tech_name(d["tech"])
    goal = f"終わると、{_listing(d['unlocks'])}が作れるようになるのだ。" if d.get("unlocks") else ""
    return [f"「{tech}」の研究を始めたのだ。{goal}",
            f"研究所は、いま「{tech}」に取りかかっているのだ。{goal}"]


def _turrets(name):
    return name.startswith(("defense-0", "defense-auto", "defense-g"))


def _plan_done(d):
    plan = plan_name(d["plan"])
    if _turrets(d["plan"]):
        return [f"{plan}を置き終えたのだ。これで少しは安心なのだ。",
                f"{plan}、配置完了なのだ！バイターが来ても撃ち返すのだ。"]
    if d["plan"].startswith("radar"):
        return [f"{plan}が完成したのだ！まわりの様子がよく見えるようになるのだ。",
                f"レーダーが立ったのだ。これで襲撃に早く気づけるのだ。"]
    return [f"{plan}が完成したのだ！全部で{d['total']}個の設備が建ったのだ。",
            f"やったのだ！{plan}の建設が終わったのだ。{d['total']}個、ぜんぶ置けたのだ。",
            f"{plan}、建設完了なのだ！設備{d['total']}個が動き出すのだ。"]


def _plan_progress(d):
    plan = plan_name(d["plan"])
    return [f"{plan}は{d['percent']}パーセントまで建ったのだ。あと{d['left']}個なのだ。",
            f"{plan}の建設は{d['total']}個のうち{d['done']}個まで来たのだ。残りは{d['left']}個なのだ。"]


def _plan_extended(d):
    plan = plan_name(d["plan"])
    return [f"{plan}の増設が終わったのだ。{d['added']}個ふえたのだ。",
            f"{plan}を広げる工事が終わったのだ！"]


def _plan_repaired(d):
    plan = plan_name(d["plan"])
    if d.get("biters"):
        return [f"バイターにこわされた{plan}を建て直したのだ。元どおりなのだ！",
                f"{plan}の修理が終わったのだ。バイターの被害から復活なのだ！"]
    return [f"{plan}の欠けていたところを建て直したのだ。",
            f"{plan}は元どおりになったのだ。"]


def _build_round(d):
    plan, why = plan_name(d["plan"]), plan_why(d["plan"]) if d.get("first") else ""
    if d["left"] == 0:  # only sent out: whether it stands is told later (plan_done)
        return [f"建設チーム{d['builders']}人が{plan}の残り{d['placing']}個を置きに行ったのだ。",
                f"{plan}は、あと{d['placing']}個なのだ。作業員{d['builders']}人が向かっているのだ。"]
    return [f"建設チーム{d['builders']}人が{plan}を建てているのだ。今回は{d['placing']}個置いて、残りは{d['left']}個なのだ。{why}",
            f"いま建てているのは{plan}なのだ。作業員{d['builders']}人で{d['placing']}個置くのだ。あと{d['left']}個なのだ。{why}",
            f"{plan}の続きなのだ。{d['builders']}人がかりで{d['placing']}個、資材がたまった分から建てていくのだ。{why}"]


def _spm_record(d):
    return [f"サイエンスパックの生産が毎分{_n(d['spm'])}個になったのだ。新記録なのだ！",
            f"新記録なのだ！サイエンスパックが1分に{_n(d['spm'])}個できているのだ。",
            f"研究の材料が毎分{_n(d['spm'])}個まで増えたのだ。これまでで一番なのだ。"]


def _first_product(d):
    item, note = item_name(d["item"]), NOTABLE.get(d["item"], "")
    return [f"はじめての{item}ができたのだ！{note}", f"{item}の生産が始まったのだ！{note}"]


def _attack(d):
    kills, buildings, workers = d["kills"], d["buildings"], d["workers"]
    if buildings:
        tail = f"{kills}匹は倒したのだ。" if kills else ""
        return [f"バイターに襲われて、設備が{buildings}個こわされたのだ…。{tail}建設チームに直してもらうのだ。",
                f"被害が出たのだ。設備{buildings}個をやられたのだ。{tail}すぐ建て直すのだ。"]
    if kills and workers:
        return [f"バイターを{kills}匹倒したけど、作業員が{workers}人やられたのだ…。すぐに交代が来るのだ。"]
    if kills:
        return [f"バイターの襲撃を撃退したのだ！{kills}匹倒して、設備の被害はゼロなのだ。",
                f"タレットがバイターを{kills}匹やっつけたのだ。工場は無事なのだ！",
                f"襲撃があったけど、{kills}匹とも返り討ちなのだ。被害なしなのだ。"]
    return [f"作業員が{workers}人やられてしまったのだ…。すぐに交代が来るのだ。",
            f"作業員{workers}人が倒れたのだ。代わりの作業員を呼ぶのだ。"]


def _enemies_near(d):
    return [f"敵が{d['count']}匹、拠点の近くに来ているのだ！タレットに任せるのだ。",
            f"バイターが{d['count']}匹、近づいているのだ。作業員は気をつけるのだ！"]


def _assault(d):
    if d["result"] == "withdrawn":
        return ["攻略部隊は巣から引き上げたのだ。準備をしなおして、また挑むのだ。",
                "巣の攻略はいったん撤退なのだ。無理はしないのだ。"]
    n = d.get("spawners") or 0
    count = f"巣を{n}つ" if 1 < n < 10 else "巣を"
    return [f"攻略部隊が{count}壊したのだ！これで襲撃が減るはずなのだ。",
            f"やったのだ！バイターの{count}つぶしたのだ。部隊は拠点に帰るのだ。"]


def _power_out(d):
    return ["大変なのだ！工場の電気が止まったのだ。発電所の石炭と設備を急いで調べるのだ！",
            f"停電なのだ！機械{d['machines']}台が止まっているのだ。まず発電所を直すのだ。"]


def _power_back(d):
    return [f"電気が戻ったのだ！いま{_n(d['mw'])}メガワット、工場がまた動き出したのだ。",
            "停電から復旧したのだ。機械がまた動き出したのだ！"]


def _radar_built(d):
    return [f"レーダーが{d['radars']}基になったのだ。まわりを見張って、襲撃に早く気づけるのだ。",
            "新しいレーダーが回り始めたのだ。見える範囲が広がるのだ。"]


def _rocket_launched(d):
    if d["rockets"] == 1:
        return ["ロケット発射なのだ！！ついに最初のロケットが宇宙へ飛んだのだ！",
                "打ち上げ成功なのだ！ボクたちの工場から、ロケットが宇宙へ飛んでいったのだ！"]
    return [f"{d['rockets']}機目のロケットが飛んだのだ！宇宙への輸送が続くのだ。"]


def _hour(d):
    return [f"プレイ時間が{d['hours']}時間になったのだ。ここまでに研究を{d['researched']}個終わらせたのだ。",
            f"始めてから{d['hours']}時間たったのだ。終わった研究は{d['researched']}個なのだ。"]


def _waiting(d):
    cause = d["cause"]
    if cause == "low_power":
        return [f"電気がぎりぎりなのだ。{_mw(d['cap'])}メガワットのうち{_mw(d['used'])}メガワットを使っているのだ。",
                f"発電所がほぼ全力なのだ。{_mw(d['used'])}メガワットも使っているのだ。そろそろ増設がいるのだ。"]
    if cause == "labs_starved":
        return [f"研究所{d['labs']}台がサイエンスパックを待っているのだ。パックの生産が追いついていないのだ。",
                f"研究が止まっているのだ。研究所{d['labs']}台にサイエンスパックが届いていないのだ。"]
    if cause == "build_waiting":
        plan = plan_name(d["plan"])
        return [f"{plan}の建設は資材待ちなのだ。あと{d['left']}個、材料がたまったら続きを建てるのだ。",
                f"建設チームはお休み中なのだ。{plan}の残り{d['left']}個ぶんの資材がたまるのを待っているのだ。"]
    if cause == "research_idle":
        return ["研究所が空いているのだ。次の研究が入るのを待っているのだ。"]
    if cause == "no_power":
        return [f"{d['machines']}台の機械にまだ電気が届いていないのだ。電柱がつながれば動き出すのだ。",
                f"電気が来ていない機械が{d['machines']}台あるのだ。配線がつながるのを待っているのだ。"]
    if cause == "shortage":
        return [f"組立機{d['total']}台のうち{d['short']}台が材料待ちなのだ。バスに材料が流れてくるのを待っているのだ。",
                f"材料が足りなくて、組立機{d['short']}台が止まっているのだ。板が届けば動くのだ。"]
    return [f"採掘機{d['total']}台のうち{d['blocked']}台は、ベルトがいっぱいで待っているのだ。鉱石は足りているのだ。",
            f"鉱石は余っているのだ。採掘機{d['blocked']}台がベルトの空きを待っているのだ。"]


TEMPLATES = {
    "research_done": _research_done, "research_started": _research_started,
    "plan_done": _plan_done, "plan_progress": _plan_progress, "build_round": _build_round,
    "spm_record": _spm_record, "first_product": _first_product, "attack": _attack,
    "enemies_near": _enemies_near, "hour": _hour, "waiting": _waiting,
    "plan_extended": _plan_extended, "plan_repaired": _plan_repaired, "assault": _assault,
    "power_out": _power_out, "power_back": _power_back, "radar_built": _radar_built,
    "rocket_launched": _rocket_launched,
}
LINK_DOWN = "ゲームサーバーの返事がないのだ。戻るまで少し待つのだ。"
LINK_UP = "ゲームサーバーとまたつながったのだ。実況を続けるのだ。"


def line(event, last=None, rng=random):
    """One spoken line for the event. `last` remembers the variant used per kind so the
    same phrasing does not come twice in a row."""
    variants = TEMPLATES[event.kind](event.data)
    choices = list(range(len(variants)))
    slot = event.kind + ":" + str(event.data.get("cause", ""))
    if last is not None and len(choices) > 1 and last.get(slot) in choices:
        choices.remove(last[slot])
    pick = rng.choice(choices)
    if last is not None:
        last[slot] = pick
    return variants[pick]
