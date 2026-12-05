"""
SRIBEESonline — what the server says to customers, in their language.

Every notification the backend writes goes through one of the templates below
and is rendered in English, Sinhala and Tamil. The in-app row is stored in the
customer's ``preferred_language``; each push is rendered for the device it is
going to (``push_tokens.language``), so the words match the app they open.

Pushes carry one title: :data:`BRAND_TITLE`. What the notification is about
goes in the body. A template marked ``standalone`` already says everything in
its message ("Your order #SB-123 is out for delivery"), so the body is just
that; otherwise the body is the headline on its own line, then the message.

Adding a template: all three languages, same ``{placeholders}`` in each.
``tests/test_notification_i18n.py`` fails otherwise.
"""
from typing import Dict, Optional, Tuple

# The app's name as it appears under the icon (AndroidManifest label).
BRAND_TITLE = "Sribees Online"

LANGUAGES: Tuple[str, ...] = ("en", "si", "ta")
DEFAULT_LANGUAGE = "en"


def normalize_lang(value: Optional[str]) -> str:
    """
    'si', 'si-LK', 'ta,en;q=0.8', 'EN' → a supported code; anything else → 'en'.

    Accepts a bare code or a whole ``Accept-Language`` header and takes the
    first language in it we support.
    """
    if not value:
        return DEFAULT_LANGUAGE
    for part in str(value).split(","):
        code = part.split(";")[0].strip().lower().split("-")[0].split("_")[0]
        if code in LANGUAGES:
            return code
    return DEFAULT_LANGUAGE


def money(amount) -> str:
    return f"Rs. {float(amount):,.2f}"


# Order status → message. Every one names the order, so the push body can be
# the message alone. The title in the app's feed is "Order #…".
_ORDER_STATUS: Dict[str, Dict[str, str]] = {
    "confirmed": {
        "en": "Your order #{order_number} has been confirmed.",
        "si": "ඔබේ ඇණවුම #{order_number} තහවුරු කළා.",
        "ta": "உங்கள் ஆர்டர் #{order_number} உறுதிப்படுத்தப்பட்டது.",
    },
    "processing": {
        "en": "We're preparing your order #{order_number}.",
        "si": "ඔබේ ඇණවුම #{order_number} සූදානම් කරමින් පවතිනවා.",
        "ta": "உங்கள் ஆர்டர் #{order_number} தயாராகிறது.",
    },
    "packed": {
        "en": "Your order #{order_number} is packed and ready to ship.",
        "si": "ඔබේ ඇණවුම #{order_number} ඇසුරුම් කර යැවීමට සූදානම්.",
        "ta": "உங்கள் ஆர்டர் #{order_number} பேக் செய்யப்பட்டு அனுப்பத் தயாராக உள்ளது.",
    },
    "ready_for_pickup": {
        "en": "Your order #{order_number} is packed and the courier is on the way to collect it.",
        "si": "ඔබේ ඇණවුම #{order_number} ඇසුරුම් කළා. එය රැගෙන යාමට කුරියර් පැමිණෙමින් සිටිනවා.",
        "ta": "உங்கள் ஆர்டர் #{order_number} பேக் செய்யப்பட்டது; அதை எடுக்க கூரியர் வருகிறார்.",
    },
    "handed_to_courier": {
        "en": "Your order #{order_number} has been handed to the courier.",
        "si": "ඔබේ ඇණවුම #{order_number} කුරියර් සේවයට භාර දුන්නා.",
        "ta": "உங்கள் ஆர்டர் #{order_number} கூரியரிடம் ஒப்படைக்கப்பட்டது.",
    },
    "shipped": {
        "en": "Your order #{order_number} is on its way.",
        "si": "ඔබේ ඇණවුම #{order_number} ඔබ වෙත එමින් පවතිනවා.",
        "ta": "உங்கள் ஆர்டர் #{order_number} உங்களை நோக்கி வருகிறது.",
    },
    "out_for_delivery": {
        "en": "Your order #{order_number} is out for delivery.",
        "si": "ඔබේ ඇණවුම #{order_number} බෙදාහැරීමට පිටත් වුණා.",
        "ta": "உங்கள் ஆர்டர் #{order_number} டெலிவரிக்காகப் புறப்பட்டுள்ளது.",
    },
    "delivered": {
        "en": "Your order #{order_number} has been delivered. Enjoy!",
        "si": "ඔබේ ඇණවුම #{order_number} ඔබට භාර දුන්නා. රසවිඳින්න!",
        "ta": "உங்கள் ஆர்டர் #{order_number} டெலிவரி செய்யப்பட்டது. மகிழுங்கள்!",
    },
    "delivery_failed": {
        "en": "We couldn't deliver your order #{order_number}. Our team will be in touch.",
        "si": "ඔබේ ඇණවුම #{order_number} බෙදාහැරීමට නොහැකි වුණා. අපේ කණ්ඩායම ඔබව සම්බන්ධ කරගනීවි.",
        "ta": "உங்கள் ஆர்டர் #{order_number} ஐ டெலிவரி செய்ய முடியவில்லை. எங்கள் குழு உங்களைத் தொடர்பு கொள்ளும்.",
    },
    "rto_initiated": {
        "en": "Your order #{order_number} is being returned to our store.",
        "si": "ඔබේ ඇණවුම #{order_number} අපේ ශාඛාවට ආපසු යවමින් පවතිනවා.",
        "ta": "உங்கள் ஆர்டர் #{order_number} எங்கள் கிளைக்குத் திருப்பி அனுப்பப்படுகிறது.",
    },
    "cancelled": {
        "en": "Your order #{order_number} has been cancelled.",
        "si": "ඔබේ ඇණවුම #{order_number} අවලංගු කළා.",
        "ta": "உங்கள் ஆர்டர் #{order_number} ரத்து செய்யப்பட்டது.",
    },
    "return_requested": {
        "en": "We've received your return request for order #{order_number}.",
        "si": "ඇණවුම #{order_number} සඳහා ඔබේ ආපසු දීමේ ඉල්ලීම ලැබුණා.",
        "ta": "ஆர்டர் #{order_number} க்கான உங்கள் திருப்பி அளிக்கும் கோரிக்கை பெறப்பட்டது.",
    },
    "return_approved": {
        "en": "Your return for order #{order_number} has been approved.",
        "si": "ඇණවුම #{order_number} සඳහා ඔබේ ආපසු දීම අනුමත කළා.",
        "ta": "ஆர்டர் #{order_number} க்கான உங்கள் திருப்பி அளிப்பு அங்கீகரிக்கப்பட்டது.",
    },
    "return_rejected": {
        "en": "Your return request for order #{order_number} could not be approved.",
        "si": "ඇණවුම #{order_number} සඳහා ඔබේ ආපසු දීමේ ඉල්ලීම අනුමත කිරීමට නොහැකි විය.",
        "ta": "ஆர்டர் #{order_number} க்கான உங்கள் திருப்பி அளிக்கும் கோரிக்கை நிராகரிக்கப்பட்டது.",
    },
    "refunded": {
        "en": "Your refund for order #{order_number} has been processed.",
        "si": "ඇණවුම #{order_number} සඳහා ඔබේ මුදල් ආපසු ගෙවා අවසන්.",
        "ta": "ஆர்டர் #{order_number} க்கான உங்கள் பணம் திருப்பி அளிக்கப்பட்டது.",
    },
}
# Legacy / synonymous states say the same as their modern twin.
_ORDER_STATUS["packing"] = _ORDER_STATUS["processing"]

_ORDER_STATUS_FALLBACK = {
    "en": "Your order #{order_number} has been updated.",
    "si": "ඔබේ ඇණවුම #{order_number} යාවත්කාලීන කළා.",
    "ta": "உங்கள் ஆர்டர் #{order_number} புதுப்பிக்கப்பட்டது.",
}

_ORDER_TITLE = {
    "en": "Order #{order_number}",
    "si": "ඇණවුම #{order_number}",
    "ta": "ஆர்டர் #{order_number}",
}


# key → {"title": {lang: str}, "message": {lang: str}, "standalone": bool}
TEMPLATES: Dict[str, dict] = {
    # A super admin added money to the customer's wallet from the admin web
    # (owner, 2026-12-03; wallet_adjustment_service.py). Deductions never push.
    "wallet.adjustment_credit": {
        "standalone": True,
        "title": {
            "en": "Added to your Sribees Wallet",
            "si": "ඔබේ Sribees Wallet එකට මුදල් බැර කළා",
            "ta": "உங்கள் Sribees Wallet இல் சேர்க்கப்பட்டது",
        },
        "message": {
            "en": "{amount} has been added to your Sribees Wallet. Use it on your next order.",
            "si": "{amount} ක් ඔබේ Sribees Wallet එකට බැර කළා. ඊළඟ ඇණවුමේදී එය භාවිත කරන්න.",
            "ta": "{amount} உங்கள் Sribees Wallet இல் சேர்க்கப்பட்டது. உங்கள் அடுத்த ஆர்டரில் பயன்படுத்துங்கள்.",
        },
    },
    "rider_wallet_change": {
        "title": {
            "en": "Change added to Sribees Wallet",
            "si": "ඉතුරු මුදල Sribees Wallet එකට බැර කළා",
            "ta": "மீதிப் பணம் Sribees Wallet இல் சேர்க்கப்பட்டது",
        },
        "message": {
            "en": "Your change of {amount} from order #{order_number} has been added to your Sribees Wallet.",
            "si": "ඇණවුම #{order_number} සඳහා ඔබට ලැබිය යුතු {amount} ඉතුරු මුදල ඔබේ Sribees Wallet එකට බැර කළා.",
            "ta": "ஆர்டர் #{order_number}க்கான உங்கள் மீதிப் பணம் {amount} உங்கள் Sribees Wallet இல் சேர்க்கப்பட்டது.",
        },
    },
    "free_delivery.granted": {
        "standalone": False,
        "title": {
            "en": "Congratulations! Free delivery is yours",
            "si": "සුභ පැතුම්! ඔබට නොමිලේ බෙදාහැරීම ලැබුණා",
            "ta": "வாழ்த்துகள்! உங்களுக்கு இலவச டெலிவரி கிடைத்துள்ளது",
        },
        "message": {
            "en": "Enjoy free delivery until {expires} (Sri Lanka time). {scope}{minimum}",
            "si": "{expires} දක්වා (ලංකාවේ වේලාවෙන්) නොමිලේ බෙදාහැරීම භුක්ති විඳින්න. {scope}{minimum}",
            "ta": "{expires} வரை (இலங்கை நேரம்) இலவச டெலிவரியைப் பெறுங்கள். {scope}{minimum}",
        },
    },
    "order.cod_final": {
        "standalone": True,
        "title": {
            "en": "Amount to pay at delivery",
            "si": "බෙදාහරින විට ගෙවිය යුතු මුදල",
            "ta": "டெலிவரியின் போது செலுத்த வேண்டிய தொகை",
        },
        "message": {
            "en": "Order #{order_number}: please keep Rs {amount} ready to pay at the door.",
            "si": "ඇණවුම #{order_number}: දොර ළඟදී ගෙවීමට රු. {amount} සූදානම් කර තබන්න.",
            "ta": "ஆர்டர் #{order_number}: வாசலில் செலுத்த ரூ. {amount} தயாராக வைத்திருங்கள்.",
        },
    },
    "order.delivery_refund": {
        "standalone": True,
        "title": {
            "en": "Delivery fee refunded",
            "si": "බෙදාහැරීමේ ගාස්තුව ආපසු ලැබුණා",
            "ta": "டெலிவரி கட்டணம் திருப்பித் தரப்பட்டது",
        },
        "message": {
            "en": "Order #{order_number}: Rs {amount} of the delivery fee you paid is back in your wallet.",
            "si": "ඇණවුම #{order_number}: ඔබ ගෙවූ බෙදාහැරීමේ ගාස්තුවෙන් රු. {amount} ඔබේ wallet එකට ආපසු දැම්මා.",
            "ta": "ஆர்டர் #{order_number}: நீங்கள் செலுத்திய டெலிவரி கட்டணத்தில் ரூ. {amount} உங்கள் wallet இல் திருப்பித் தரப்பட்டது.",
        },
    },
    "order.placed": {
        "standalone": True,
        "title": {
            "en": "Order placed",
            "si": "ඇණවුම ලැබුණා",
            "ta": "ஆர்டர் பெறப்பட்டது",
        },
        "message": {
            "en": "Your order #{order_number} has been placed successfully.",
            "si": "ඔබේ ඇණවුම #{order_number} සාර්ථකව ලැබුණා.",
            "ta": "உங்கள் ஆர்டர் #{order_number} வெற்றிகரமாகப் பெறப்பட்டது.",
        },
    },
    "payment.success": {
        "standalone": True,
        "title": {
            "en": "Payment successful",
            "si": "ගෙවීම සාර්ථකයි",
            "ta": "கட்டணம் வெற்றிகரமாகச் செலுத்தப்பட்டது",
        },
        "message": {
            "en": "Payment of {amount} received for order #{order_number}.",
            "si": "ඇණවුම #{order_number} සඳහා {amount} ක ගෙවීම ලැබුණා.",
            "ta": "ஆர்டர் #{order_number} க்கான {amount} கட்டணம் பெறப்பட்டது.",
        },
    },
    "cashback.settled.one": {
        "standalone": True,
        "title": {
            "en": "Cashback added to your wallet",
            "si": "Cashback ඔබේ Wallet එකට එකතු විය",
            "ta": "கேஷ்பேக் உங்கள் வாலட்டில் சேர்ந்தது",
        },
        "message": {
            "en": "{amount} cashback from order #{order_number} is now in your wallet.",
            "si": "ඇණවුම #{order_number} න් {amount} Cashback දැන් ඔබේ Wallet එකේ.",
            "ta": "ஆர்டர் #{order_number} இலிருந்து {amount} கேஷ்பேக் இப்போது உங்கள் வாலட்டில் உள்ளது.",
        },
    },
    "cashback.settled.many": {
        "standalone": True,
        "title": {
            "en": "Cashback added to your wallet",
            "si": "Cashback ඔබේ Wallet එකට එකතු විය",
            "ta": "கேஷ்பேக் உங்கள் வாலட்டில் சேர்ந்தது",
        },
        "message": {
            "en": "{amount} cashback from {count} orders is now in your wallet.",
            "si": "ඇණවුම් {count} කින් {amount} Cashback දැන් ඔබේ Wallet එකේ.",
            "ta": "{count} ஆர்டர்களிலிருந்து {amount} கேஷ்பேக் இப்போது உங்கள் வாலட்டில் உள்ளது.",
        },
    },
    "loyalty.level.reward": {
        "standalone": True,
        "title": {
            "en": "Welcome to {tier}",
            "si": "{tier} මට්ටමට සාදරයෙන් පිළිගනිමු",
            "ta": "{tier} நிலைக்கு வரவேற்கிறோம்",
        },
        "message": {
            "en": "You've reached {tier}! Your reward: {reward}.",
            "si": "ඔබ {tier} මට්ටමට ළඟා වුණා! ඔබේ තෑග්ග: {reward}.",
            "ta": "நீங்கள் {tier} நிலையை அடைந்துள்ளீர்கள்! உங்கள் வெகுமதி: {reward}.",
        },
    },
    "loyalty.level.plain": {
        "standalone": True,
        "title": {
            "en": "Welcome to {tier}",
            "si": "{tier} මට්ටමට සාදරයෙන් පිළිගනිමු",
            "ta": "{tier} நிலைக்கு வரவேற்கிறோம்",
        },
        "message": {
            "en": "You've reached {tier} with {points} points.",
            "si": "ලකුණු {points} ක් සමඟ ඔබ {tier} මට්ටමට ළඟා වුණා.",
            "ta": "{points} புள்ளிகளுடன் நீங்கள் {tier} நிலையை அடைந்துள்ளீர்கள்.",
        },
    },
    "referral.ready.one": {
        "standalone": False,
        "title": {
            "en": "Your referral earnings are ready",
            "si": "ඔබේ යොමු කිරීම් ආදායම සූදානම්",
            "ta": "உங்கள் பரிந்துரை வருமானம் தயார்",
        },
        "message": {
            "en": "{amount} is ready to move into your wallet.",
            "si": "{amount} ඔබේ Wallet එකට මාරු කිරීමට සූදානම්.",
            "ta": "{amount} உங்கள் வாலட்டுக்கு மாற்றத் தயாராக உள்ளது.",
        },
    },
    "referral.ready.many": {
        "standalone": False,
        "title": {
            "en": "Your referral earnings are ready",
            "si": "ඔබේ යොමු කිරීම් ආදායම සූදානම්",
            "ta": "உங்கள் பரிந்துரை வருமானம் தயார்",
        },
        "message": {
            "en": "{amount} from {orders} orders is ready to move into your wallet.",
            "si": "ඇණවුම් {orders} කින් {amount} ඔබේ Wallet එකට මාරු කිරීමට සූදානම්.",
            "ta": "{orders} ஆர்டர்களிலிருந்து {amount} உங்கள் வாலட்டுக்கு மாற்றத் தயாராக உள்ளது.",
        },
    },
    "promo.gift": {
        "standalone": False,
        "title": {
            "en": "A gift from your branch 🎁",
            "si": "ඔබේ ශාඛාවෙන් තෑග්ගක් 🎁",
            "ta": "உங்கள் கிளையிலிருந்து ஒரு பரிசு 🎁",
        },
        "message": {
            "en": "{off} with code {code}. Valid for {days} days.",
            "si": "{code} කේතය සමඟ {off}. දින {days} ක් වලංගුයි.",
            "ta": "{code} குறியீட்டுடன் {off}. {days} நாட்களுக்குச் செல்லுபடியாகும்.",
        },
    },
    # A coupon the admin chose to announce, sent when it starts (owner,
    # 2026-11-13; coupon_announce_worker.py). Tapping opens Offers.
    "coupon.announce": {
        "standalone": True,
        "title": {
            "en": "A coupon for you 🎁",
            "si": "ඔබට කූපනයක් 🎁",
            "ta": "உங்களுக்கு ஒரு கூப்பன் 🎁",
        },
        "message": {
            "en": "Get {off} with code {code}. Tap to see it in your offers.",
            "si": "{code} කේතයෙන් {off} ලබාගන්න. ඔබේ දීමනා බලන්න මෙතන ඔබන්න.",
            "ta": "{code} குறியீட்டுடன் {off} பெறுங்கள். உங்கள் சலுகைகளில் பார்க்க தட்டவும்.",
        },
    },
    "coupon.expiring": {
        "standalone": True,
        "title": {
            "en": "Your coupon ends soon ⏰",
            "si": "ඔබේ කූපනය ඉක්මනින් අවසන් වේ ⏰",
            "ta": "உங்கள் கூப்பன் விரைவில் முடிவடைகிறது ⏰",
        },
        "message": {
            "en": "{off} with {code} ends in {hours} hours. Use it before it's gone!",
            "si": "{code} සමඟ {off} තව පැය {hours}කින් අවසන් වේ. කලින්ම පාවිච්චි කරන්න!",
            "ta": "{code} உடன் {off} இன்னும் {hours} மணி நேரத்தில் முடிவடைகிறது. முன்பே பயன்படுத்துங்கள்!",
        },
    },
    # First-order nudge (owner, 2026-11-12; first_order_nudge_worker.py). The
    # free-delivery copy is chosen only while the customer's branch offer is
    # live, and {min} / {end} come from that offer at send time.
    "nudge.first_order.offer_min": {
        "standalone": True,
        "title": {
            "en": "Your first order 🛒",
            "si": "ඔබේ පළමු ඇණවුම 🛒",
            "ta": "உங்கள் முதல் ஆர்டர் 🛒",
        },
        "message": {
            "en": "Hi {name}! 🐝 Sribees Online now delivers to your door in {area}. Free delivery on orders over Rs. {min}, until {end} only. Place your first order today!",
            "si": "හායි {name}! 🐝 Sribees Online දැන් {area} පැත්තටත් ගෙදරටම බඩු ගෙනත් දෙනවා. රු. {min}ට වැඩි ඇණවුම්වලට ඩිලිවරි නොමිලේ, {end} දක්වා විතරයි. ඔබේ පළමු ඇණවුම අදම දාන්න!",
            "ta": "வணக்கம் {name}! 🐝 Sribees Online இப்போது {area} பகுதிக்கும் உங்கள் வீட்டுக்கே பொருட்களைக் கொண்டு வருகிறது. ரூ. {min}க்கு மேற்பட்ட ஆர்டர்களுக்கு டெலிவரி இலவசம், {end} வரை மட்டுமே. உங்கள் முதல் ஆர்டரை இன்றே செய்யுங்கள்!",
        },
    },
    "nudge.first_order.offer": {
        "standalone": True,
        "title": {
            "en": "Your first order 🛒",
            "si": "ඔබේ පළමු ඇණවුම 🛒",
            "ta": "உங்கள் முதல் ஆர்டர் 🛒",
        },
        "message": {
            "en": "Hi {name}! 🐝 Sribees Online now delivers to your door in {area}. Free delivery on every order, until {end} only. Place your first order today!",
            "si": "හායි {name}! 🐝 Sribees Online දැන් {area} පැත්තටත් ගෙදරටම බඩු ගෙනත් දෙනවා. හැම ඇණවුමකටම ඩිලිවරි නොමිලේ, {end} දක්වා විතරයි. ඔබේ පළමු ඇණවුම අදම දාන්න!",
            "ta": "வணக்கம் {name}! 🐝 Sribees Online இப்போது {area} பகுதிக்கும் உங்கள் வீட்டுக்கே பொருட்களைக் கொண்டு வருகிறது. எல்லா ஆர்டர்களுக்கும் டெலிவரி இலவசம், {end} வரை மட்டுமே. உங்கள் முதல் ஆர்டரை இன்றே செய்யுங்கள்!",
        },
    },
    "nudge.first_order.area": {
        "standalone": True,
        "title": {
            "en": "Your first order 🛒",
            "si": "ඔබේ පළමු ඇණවුම 🛒",
            "ta": "உங்கள் முதல் ஆர்டர் 🛒",
        },
        "message": {
            "en": "Hi {name}! 🐝 Sribees Online now delivers to your door in {area}. Place your first order today!",
            "si": "හායි {name}! 🐝 Sribees Online දැන් {area} පැත්තටත් ගෙදරටම බඩු ගෙනත් දෙනවා. ඔබේ පළමු ඇණවුම අදම දාන්න!",
            "ta": "வணக்கம் {name}! 🐝 Sribees Online இப்போது {area} பகுதிக்கும் உங்கள் வீட்டுக்கே பொருட்களைக் கொண்டு வருகிறது. உங்கள் முதல் ஆர்டரை இன்றே செய்யுங்கள்!",
        },
    },
    "nudge.first_order.general": {
        "standalone": True,
        "title": {
            "en": "Your first order 🛒",
            "si": "ඔබේ පළමු ඇණවුම 🛒",
            "ta": "உங்கள் முதல் ஆர்டர் 🛒",
        },
        "message": {
            "en": "Hi {name}! 🐝 Welcome to Sribees Online. Add your address in the app to see if we deliver to you, then place your first order!",
            "si": "හායි {name}! 🐝 Sribees Online වෙත සාදරයෙන් පිළිගන්නවා. App එකේ ඔබේ ලිපිනය දාලා අපි ඔබේ පැත්තට එනවාද බලන්න, ඊට පස්සේ ඔබේ පළමු ඇණවුම දාන්න!",
            "ta": "வணக்கம் {name}! 🐝 Sribees Online-க்கு வரவேற்கிறோம். நாங்கள் உங்கள் பகுதிக்கு டெலிவரி செய்கிறோமா என்று பார்க்க ஆப்பில் உங்கள் முகவரியைச் சேர்த்து, பிறகு உங்கள் முதல் ஆர்டரைச் செய்யுங்கள்!",
        },
    },
    "price.drop": {
        "standalone": True,
        "title": {
            "en": "Price drop! 🎉",
            "si": "මිල අඩු වුණා! 🎉",
            "ta": "விலை குறைந்தது! 🎉",
        },
        "message": {
            "en": "{product} is now {price} ({percent}% off).",
            "si": "{product} දැන් {price} යි ({percent}% අඩුවෙන්).",
            "ta": "{product} இப்போது {price} ({percent}% தள்ளுபடி).",
        },
    },
}

# A coupon handed over as a reward, inside a loyalty message.
_REWARD = {
    "en": "{off} with code {code}, valid {days} days",
    "si": "{code} කේතය සමඟ {off}, දින {days} ක් වලංගුයි",
    "ta": "{code} குறியீட்டுடன் {off}, {days} நாட்கள் செல்லுபடியாகும்",
}

_OFF = {
    "percentage": {"en": "{value}% off", "si": "{value}% වට්ටමක්", "ta": "{value}% தள்ளுபடி"},
    "fixed": {"en": "{value} off", "si": "{value} ක වට්ටමක්", "ta": "{value} தள்ளுபடி"},
}


class _Keep(dict):
    """format_map that leaves an unknown {placeholder} as-is instead of raising."""

    def __missing__(self, key):
        return "{" + key + "}"


def _fill(text: str, params: dict) -> str:
    return text.format_map(_Keep(params))


def _pick(table: Dict[str, str], lang: str) -> str:
    return table.get(lang) or table[DEFAULT_LANGUAGE]


def coupon_value(discount_type: str, value, lang: str) -> str:
    """'15% off' / 'Rs. 350.00 off', in ``lang``."""
    kind = "percentage" if discount_type == "percentage" else "fixed"
    shown = f"{float(value):g}" if kind == "percentage" else money(value)
    return _fill(_pick(_OFF[kind], normalize_lang(lang)), {"value": shown})


def reward_text(discount_type: str, value, code: str, days: int, lang: str) -> str:
    """"15% off with code GOLD-AB12, valid 30 days", in ``lang``."""
    lang = normalize_lang(lang)
    off = coupon_value(discount_type, value, lang)
    return _fill(_pick(_REWARD, lang), {"off": off, "code": code, "days": days})


def is_standalone(key: str) -> bool:
    if key.startswith("order.status."):
        return True
    return bool(TEMPLATES[key].get("standalone"))


def render(key: str, lang: str, params: Optional[dict] = None) -> Tuple[str, str]:
    """(title, message) for template ``key`` in ``lang``."""
    lang = normalize_lang(lang)
    params = params or {}
    if key.startswith("order.status."):
        status = key[len("order.status."):]
        message = _pick(_ORDER_STATUS.get(status, _ORDER_STATUS_FALLBACK), lang)
        return _fill(_pick(_ORDER_TITLE, lang), params), _fill(message, params)
    template = TEMPLATES[key]
    return (
        _fill(_pick(template["title"], lang), params),
        _fill(_pick(template["message"], lang), params),
    )


def render_all(key: str, params: Optional[dict] = None, per_lang_params=None) -> Dict[str, Tuple[str, str]]:
    """
    (title, message) for every language.

    ``per_lang_params(lang)`` may add parameters that are themselves
    language-specific, such as a coupon's "15% off".
    """
    out = {}
    for lang in LANGUAGES:
        merged = dict(params or {})
        if per_lang_params is not None:
            merged.update(per_lang_params(lang))
        out[lang] = render(key, lang, merged)
    return out


def literal_all(title: str, message: str) -> Dict[str, Tuple[str, str]]:
    """The same text for every language — for copy that arrives already written."""
    return dict.fromkeys(LANGUAGES, (title, message))


def localized_all(title: Dict[str, str], message: Dict[str, str]) -> Dict[str, Tuple[str, str]]:
    """Per-language copy a person wrote (a campaign); blanks fall back to English."""
    out = {}
    for lang in LANGUAGES:
        t = (title.get(lang) or "").strip() or (title.get(DEFAULT_LANGUAGE) or "").strip()
        m = (message.get(lang) or "").strip() or (message.get(DEFAULT_LANGUAGE) or "").strip()
        out[lang] = (t, m)
    return out


def push_body(title: str, message: str, standalone: bool) -> str:
    """The body under :data:`BRAND_TITLE`: the message, headed by the title when it needs one."""
    if standalone or not title:
        return message
    if not message:
        return title
    return f"{title}\n{message}"
