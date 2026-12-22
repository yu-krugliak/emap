"""Manually curated gazetteer entries for foreign places and seas.

КАТОТТГ and the Ukraine OSM extract don't include foreign launch sites or marine areas,
so we keep them here.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SeedPlace:
    name: str
    level: str  # "foreign" | "water"
    lat: float
    lon: float
    alt_names: tuple[str, ...] = ()
    population: int | None = None
    # (min_lon, min_lat, max_lon, max_lat), turned into a rough polygon for big areas.
    bbox: tuple[float, float, float, float] | None = None


WATER_SEEDS: tuple[SeedPlace, ...] = (
    SeedPlace(
        name="Чорне море",
        level="water",
        lat=44.60,
        lon=31.80,
        alt_names=(
            "акваторія Чорного моря",
            "Черное море",
            "Black Sea",
        ),
        bbox=(29.50, 43.20, 36.60, 46.60),
    ),
    SeedPlace(
        name="Азовське море",
        level="water",
        lat=46.05,
        lon=36.50,
        alt_names=(
            "акваторія Азовського моря",
            "Азовское море",
            "Sea of Azov",
        ),
        bbox=(34.80, 45.25, 39.00, 47.25),
    ),
    SeedPlace(
        name="Каспійське море",
        level="water",
        lat=44.50,
        lon=49.50,
        alt_names=("акваторія Каспійського моря", "Каспийское море", "Caspian Sea"),
        bbox=(46.50, 41.00, 52.50, 47.00),
    ),
    SeedPlace(
        name="Київське водосховище",
        level="water",
        lat=50.90,
        lon=30.50,
        alt_names=("Київське море", "Киевское водохранилище", "Kyiv Reservoir"),
        bbox=(30.30, 50.59, 30.72, 51.25),
    ),
    SeedPlace(
        name="Канівське водосховище",
        level="water",
        lat=50.00,
        lon=31.10,
        alt_names=("Каневское водохранилище", "Kaniv Reservoir"),
        bbox=(30.60, 49.76, 31.50, 50.40),
    ),
    SeedPlace(
        name="Кременчуцьке водосховище",
        level="water",
        lat=49.28,
        lon=32.65,
        alt_names=("Кременчугское водохранилище", "Kremenchuk Reservoir"),
        bbox=(31.95, 49.05, 33.25, 49.60),
    ),
    SeedPlace(
        name="Кам'янське водосховище",
        level="water",
        lat=48.80,
        lon=34.15,
        alt_names=("Дніпродзержинське водосховище", "Kamianske Reservoir"),
    ),
    SeedPlace(
        name="Дніпровське водосховище",
        level="water",
        lat=48.10,
        lon=35.10,
        alt_names=("Днепровское водохранилище", "Dnipro Reservoir"),
    ),
    SeedPlace(
        name="Каховське водосховище",
        level="water",
        lat=47.45,
        lon=34.25,
        alt_names=("Каховское водохранилище", "Kakhovka Reservoir"),
    ),
    SeedPlace(
        name="Дніпро",
        level="water",
        lat=49.00,
        lon=33.00,
        alt_names=("річка Дніпро", "р. Дніпро", "Днепр", "Dnipro River"),
    ),
    SeedPlace(
        name="Десна",
        level="water",
        lat=51.30,
        lon=31.20,
        alt_names=("річка Десна", "р. Десна", "Desna River"),
    ),
    SeedPlace(
        name="Дністер",
        level="water",
        lat=48.55,
        lon=27.30,
        alt_names=("річка Дністер", "р. Дністер", "Днестр", "Dniester"),
    ),
    SeedPlace(
        name="Південний Буг",
        level="water",
        lat=48.10,
        lon=30.90,
        alt_names=("річка Південний Буг", "р. Південний Буг", "Южный Буг", "Southern Bug"),
    ),
    SeedPlace(
        name="Сіверський Донець",
        level="water",
        lat=49.15,
        lon=37.40,
        alt_names=("річка Сіверський Донець", "Северский Донец", "Siverskyi Donets"),
    ),
    SeedPlace(
        name="Дунай",
        level="water",
        lat=45.35,
        lon=29.00,
        alt_names=("річка Дунай", "р. Дунай", "Danube"),
    ),
)

FOREIGN_SEEDS: tuple[SeedPlace, ...] = (
    # Russia: regions and common launch/attack sites
    SeedPlace("Брянськ", "foreign", 53.2436, 34.3634, ("Брянск", "Bryansk"), 373000),
    SeedPlace(
        "Брянська область",
        "foreign",
        52.95,
        33.40,
        ("Брянщина", "Брянская область", "Bryansk Oblast"),
        bbox=(31.2, 51.8, 35.3, 54.0),
    ),
    SeedPlace("Курськ", "foreign", 51.7304, 36.1926, ("Курск", "Kursk"), 440000),
    SeedPlace(
        "Курська область",
        "foreign",
        51.65,
        36.00,
        ("Курщина", "Курская область", "Kursk Oblast"),
        bbox=(34.1, 50.9, 38.5, 52.4),
    ),
    SeedPlace(
        "Бєлгород", "foreign", 50.5997, 36.5983, ("Белгород", "Білгород", "Belgorod"), 339000
    ),
    SeedPlace(
        "Бєлгородська область",
        "foreign",
        50.70,
        37.40,
        ("Белгородская область", "Бєлгородщина", "Belgorod Oblast"),
        bbox=(35.3, 49.8, 39.3, 51.4),
    ),
    SeedPlace("Воронеж", "foreign", 51.6608, 39.2003, ("Вороніж", "Voronezh"), 1057000),
    SeedPlace(
        "Воронезька область",
        "foreign",
        51.00,
        40.20,
        ("Воронежская область", "Voronezh Oblast"),
        bbox=(38.2, 49.6, 42.9, 52.1),
    ),
    SeedPlace("Орел", "foreign", 52.9685, 36.0692, ("Орёл", "Oryol"), 303000),
    SeedPlace("Орловська область", "foreign", 52.85, 36.45, ("Орловская область", "Oryol Oblast")),
    SeedPlace("Ростов-на-Дону", "foreign", 47.2357, 39.7015, ("Ростов", "Rostov-on-Don"), 1142000),
    SeedPlace(
        "Ростовська область",
        "foreign",
        47.80,
        41.00,
        ("Ростовская область", "Rostov Oblast"),
        bbox=(38.2, 45.9, 44.3, 50.2),
    ),
    SeedPlace("Таганрог", "foreign", 47.2362, 38.8969, ("Taganrog",), 245000),
    SeedPlace(
        "Приморсько-Ахтарськ",
        "foreign",
        46.0468,
        38.1749,
        ("Приморско-Ахтарск", "Primorsko-Akhtarsk"),
        31000,
    ),
    SeedPlace("Єйськ", "foreign", 46.7114, 38.2739, ("Ейск", "Yeysk"), 82000),
    SeedPlace("Міллерово", "foreign", 48.9228, 40.3962, ("Миллерово", "Millerovo"), 35000),
    SeedPlace("Морозовськ", "foreign", 48.3536, 41.8294, ("Морозовск", "Morozovsk"), 24000),
    SeedPlace("Шаталово", "foreign", 54.3408, 32.4730, ("Shatalovo",)),
    SeedPlace("Смоленськ", "foreign", 54.7826, 32.0453, ("Смоленск", "Smolensk"), 316000),
    SeedPlace("Смоленська область", "foreign", 54.85, 33.10, ("Смоленская область",)),
    SeedPlace(
        "Енгельс", "foreign", 51.4831, 46.1246, ("Энгельс", "Engels", "аеродром Енгельс"), 225000
    ),
    SeedPlace("Саратов", "foreign", 51.5336, 46.0343, ("Saratov",), 901000),
    SeedPlace("Ахтубінськ", "foreign", 48.2784, 46.1712, ("Ахтубинск", "Akhtubinsk"), 35000),
    SeedPlace(
        "Капустин Яр",
        "foreign",
        48.5789,
        45.7478,
        ("полигон Капустин Яр", "полігон Капустин Яр", "Kapustin Yar"),
    ),
    SeedPlace("Саваслейка", "foreign", 55.4436, 42.3106, ("аеродром Саваслейка", "Savasleyka")),
    SeedPlace("Оленья", "foreign", 68.1516, 33.4650, ("аеродром Оленья", "Оленєгорськ", "Olenya")),
    SeedPlace("Моздок", "foreign", 43.7432, 44.6584, ("Mozdok",), 36000),
    SeedPlace(
        "Новоросійськ", "foreign", 44.7239, 37.7687, ("Новороссийск", "Novorossiysk"), 262000
    ),
    SeedPlace("Туапсе", "foreign", 44.1003, 39.0772, ("Tuapse",), 61000),
    SeedPlace("Краснодар", "foreign", 45.0355, 38.9753, ("Krasnodar",), 1121000),
    SeedPlace("Краснодарський край", "foreign", 45.10, 39.00, ("Краснодарский край", "Кубань")),
    SeedPlace("Сочі", "foreign", 43.5855, 39.7231, ("Сочи", "Sochi"), 466000),
    SeedPlace("Липецьк", "foreign", 52.6088, 39.5992, ("Липецк", "Lipetsk"), 496000),
    SeedPlace("Тамбов", "foreign", 52.7212, 41.4523, ("Tambov",), 261000),
    SeedPlace("Волгоград", "foreign", 48.7080, 44.5133, ("Volgograd",), 1028000),
    SeedPlace("Астрахань", "foreign", 46.3479, 48.0336, ("Astrakhan",), 475000),
    SeedPlace("Астраханська область", "foreign", 46.90, 47.60, ("Астраханская область",)),
    SeedPlace("Москва", "foreign", 55.7558, 37.6173, ("Moscow",), 13000000),
    SeedPlace(
        "Московська область",
        "foreign",
        55.70,
        37.60,
        ("Підмосков'я", "Подмосковье", "Московская область", "Moscow Oblast"),
        bbox=(35.1, 54.2, 40.2, 56.9),
    ),
    SeedPlace(
        "Санкт-Петербург", "foreign", 59.9343, 30.3351, ("Пітер", "Saint Petersburg"), 5600000
    ),
    SeedPlace("Калуга", "foreign", 54.5293, 36.2754, ("Kaluga",), 337000),
    SeedPlace("Тула", "foreign", 54.1931, 37.6173, ("Tula",), 473000),
    SeedPlace("Рязань", "foreign", 54.6295, 39.7419, ("Ryazan",), 528000),
    SeedPlace(
        "Шайківка", "foreign", 54.2266, 34.3694, ("Шайковка", "аеродром Шайківка", "Shaykovka")
    ),
    # Belarus
    SeedPlace(
        "Білорусь", "foreign", 53.7098, 27.9534, ("Республіка Білорусь", "Беларусь", "Belarus")
    ),
    SeedPlace("Мінськ", "foreign", 53.9006, 27.5590, ("Минск", "Minsk"), 1996000),
    SeedPlace("Гомель", "foreign", 52.4345, 30.9754, ("Gomel",), 501000),
    SeedPlace("Гомельська область", "foreign", 52.30, 29.80, ("Гомельская область",)),
    SeedPlace("Брест", "foreign", 52.0976, 23.7341, ("Brest",), 342000),
    SeedPlace("Мозир", "foreign", 52.0495, 29.2456, ("Мозырь", "Mozyr"), 105000),
    SeedPlace("Мачулищі", "foreign", 53.7833, 27.5667, ("Мачулищи", "аеродром Мачулищі")),
    SeedPlace("Барановичі", "foreign", 53.1327, 26.0139, ("Барановичи", "Baranavichy"), 172000),
    SeedPlace("Зябрівка", "foreign", 52.3044, 31.1647, ("Зябровка", "аеродром Зябрівка")),
    # Neighbors & Moldova/Transnistria
    SeedPlace("Придністров'я", "foreign", 46.84, 29.63, ("ПМР", "Приднестровье", "Transnistria")),
    SeedPlace("Тирасполь", "foreign", 46.8403, 29.6433, ("Tiraspol",), 133000),
    SeedPlace("Молдова", "foreign", 47.0105, 28.8638, ("Республіка Молдова", "Moldova")),
    SeedPlace("Румунія", "foreign", 45.9432, 24.9668, ("Romania", "Румыния")),
    SeedPlace("Польща", "foreign", 51.9194, 19.1451, ("Poland", "Польша")),
    SeedPlace("Росія", "foreign", 55.7558, 37.6173, ("РФ", "Россия", "Russia")),
)

ALL_SEEDS: tuple[SeedPlace, ...] = (*WATER_SEEDS, *FOREIGN_SEEDS)
