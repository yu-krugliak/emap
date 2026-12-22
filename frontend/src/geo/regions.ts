// Full Ukrainian and English oblast names keyed by KATOTTG code,
// since the backend gazetteer only stores short Ukrainian names like "Київська".
const NAMES: Record<string, { uk: string; en: string }> = {
  UA01000000000013043: { uk: "Автономна Республіка Крим", en: "Autonomous Republic of Crimea" },
  UA05000000000010236: { uk: "Вінницька область", en: "Vinnytsia Oblast" },
  UA07000000000024379: { uk: "Волинська область", en: "Volyn Oblast" },
  UA12000000000090473: { uk: "Дніпропетровська область", en: "Dnipropetrovsk Oblast" },
  UA14000000000091971: { uk: "Донецька область", en: "Donetsk Oblast" },
  UA18000000000041385: { uk: "Житомирська область", en: "Zhytomyr Oblast" },
  UA21000000000011690: { uk: "Закарпатська область", en: "Zakarpattia Oblast" },
  UA23000000000064947: { uk: "Запорізька область", en: "Zaporizhzhia Oblast" },
  UA26000000000069363: { uk: "Івано-Франківська область", en: "Ivano-Frankivsk Oblast" },
  UA32000000000030281: { uk: "Київська область", en: "Kyiv Oblast" },
  UA35000000000016081: { uk: "Кіровоградська область", en: "Kirovohrad Oblast" },
  UA44000000000018893: { uk: "Луганська область", en: "Luhansk Oblast" },
  UA46000000000026241: { uk: "Львівська область", en: "Lviv Oblast" },
  UA48000000000039575: { uk: "Миколаївська область", en: "Mykolaiv Oblast" },
  UA51000000000030770: { uk: "Одеська область", en: "Odesa Oblast" },
  UA53000000000028050: { uk: "Полтавська область", en: "Poltava Oblast" },
  UA56000000000066151: { uk: "Рівненська область", en: "Rivne Oblast" },
  UA59000000000057109: { uk: "Сумська область", en: "Sumy Oblast" },
  UA61000000000060328: { uk: "Тернопільська область", en: "Ternopil Oblast" },
  UA63000000000041885: { uk: "Харківська область", en: "Kharkiv Oblast" },
  UA65000000000030969: { uk: "Херсонська область", en: "Kherson Oblast" },
  UA68000000000099709: { uk: "Хмельницька область", en: "Khmelnytskyi Oblast" },
  UA71000000000010357: { uk: "Черкаська область", en: "Cherkasy Oblast" },
  UA73000000000044923: { uk: "Чернівецька область", en: "Chernivtsi Oblast" },
  UA74000000000025378: { uk: "Чернігівська область", en: "Chernihiv Oblast" },
  UA80000000000093317: { uk: "м. Київ", en: "Kyiv City" },
  UA85000000000065278: { uk: "м. Севастополь", en: "Sevastopol" },
};

export function regionName(code: string, lang: string, fallback?: string): string {
  const entry = NAMES[code];
  if (!entry) {
    return fallback ?? code;
  }
  return lang === "en" ? entry.en : entry.uk;
}
