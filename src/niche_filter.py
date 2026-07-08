"""Ниша-фильтр товаров для отбора Bot1 (оператор 29.06: переключить на качественный
источник, убрать мусор не по нише). Ниша клиента = beauty / skincare / hair / makeup /
nails / teeth / БАДы-wellness / похудение / загар / body care / fragrance.

Используется и при ингесте (apply_filter), и для очистки существующего пула.
"""
import re

# Положительные ключи ниши (расширенный набор: косметика + добавки/wellness + похудение)
_NICHE = re.compile(r"""(
    skin|serum|cream|moistur|collagen|retinol|hyaluron|niacinamide|peptide|ceramide|
    exfoliat|toner|cleanser|micellar|sunscreen|spf|\bsun\b|acne|blemish|pore|glow|
    \bglow\b|brighten|dark\s?spot|anti[-\s]?aging|wrinkle|\bmask\b|sheet\s?mask|balm|
    lotion|body\s?wash|shower\s?gel|\bsoap\b|deodorant|\bscrub\b|\bspa\b|
    hair|shampoo|conditioner|scalp|keratin|dandruff|biotin|\bwig\b|edge\s?control|
    \blash|mascara|makeup|\bmake[-\s]?up|lipstick|lip\s|lip$|\blips\b|gloss|\btint\b|
    foundation|concealer|blush|bronzer|highlighter|setting\s?spray|loose\s?powder|
    pressed\s?powder|\bbrow|eyelin|eyeshadow|\bkajal\b|primer|\bbb\s?cream|cc\s?cream|
    nail|manicure|pedicure|cuticle|gel\s?polish|press[-\s]?on|
    teeth|tooth|dental|whiten|mouthwash|floss|
    slim|weight\s?loss|fat\s?burn|cellulite|detox|metabol|appetite|\bketo\b|
    tann|self[-\s]?tan|\bbronz|
    perfume|fragrance|\beau\s?de|cologne|body\s?mist|body\s?spray|
    vitamin|supplement|capsule|softgel|gummies|gummy|probiotic|prebiotic|omega|
    magnesium|zinc|berberine|ashwagandha|turmeric|\bnmn\b|\bnad\b|creatine|electrolyte|
    \bbcaa\b|protein|nootropic|melatonin|\bsleep\b|\bgut\b|\bliver\b|joint|menopause|
    hormone|fertility|prenatal|\biron\b|\bb12\b|\bd3\b|\bk2\b|elderberry|sea\s?moss|
    \blube\b|intimate|feminine|\bnipple\b|\bbreast\b|stretch\s?mark|
    eyebrow|microblad|botox|filler|derma|cosmetic|beauty|skincare|
    contour|\bpalette\b|face\s?shape|complexion
)""", re.I | re.X)

# Явный мусор (не ниша) — для подстраховки/логов (одежда, электроника, дом, кухня,
# инструменты, авто, мебель, питомцы, детские товары).
_JUNK = re.compile(r"""(
    \bmop\b|toilet\s?roll|wheel\s?cleaner|\bvest\b|\bdress\b|\bbra\b|\bpanties\b|brief|
    legging|\bjean|trouser|\bshorts\b|\bshirt|hoodie|jacket|\bcoat\b|\bshoe|sneaker|sock|
    \bbag\b|backpack|wallet|blender|\bfan\b|\bheater\b|\bkettle|toaster|fridge|freezer|
    vacuum|\bcharger\b|cable|\bphone\s?case|earbuds|headphone|speaker|\bbulb\b|\blamp\b|
    \btowel\b|dishcloth|bedding|\bpillow|blanket|curtain|\brug\b|\bmat\b|storage|organizer|
    \bdrill\b|wrench|\btool\b|screwdriver|\bcar\b|tyre|\btire\b|\bscooter|\bbike\b|
    \bdog\b|\bcat\b|\bpet\b|litter|\bbaby\b|stroller|diaper|nappy|\btoy\b|abaya|prayer|
    \bgarden|\bplant\b|\bseeds\b|\bgrill\b|\bbbq\b|cookware|\bpan\b|\bpot\b|cutlery|
    hair\s?dryer|blow\s?dry|\bstraighten|curling\s?iron|flat\s?iron|\bipl\b|epilator|
    \bshaver\b|\btrimmer\b|
    \bpaint\b|watercolou?r|\bcrayon|\bmarkers?\b
)""", re.I | re.X)


def is_niche(title: str) -> bool:
    """True если товар в нише клиента (beauty/wellness/похудение).
    JUNK-слова (dog/mop/toilet/blender/dress...) ВСЕГДА дисквалифицируют — даже если
    в названии случайно есть ниша-слово (напр. 'Dog ... Natural Oil')."""
    t = title or ""
    if _JUNK.search(t):
        return False
    return bool(_NICHE.search(t))


def niche_reason(title: str) -> str:
    """Для отладки: 'niche' / 'junk' / 'unknown'."""
    if is_niche(title):
        return "niche"
    if _JUNK.search(title or ""):
        return "junk"
    return "off_niche"
