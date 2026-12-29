"""Protected names and slogans to screen for.

A starter list for a gym + office-humor shop, not a trademark search: a clean
result does not mean a phrase is free to use. Add terms as you meet them.

BLOCKED   famous marks with no ordinary meaning that a shirt here would need.
AMBIGUOUS marks that are also everyday words ("excel at it", "zoom call").
          They only warn, because a person has to read the context.
"""

BLOCKED: tuple[str, ...] = (
    # sportswear and gym
    "nike", "just do it", "adidas", "reebok", "under armour", "lululemon",
    "gymshark", "crossfit", "peloton", "planet fitness", "orangetheory",
    "ironman", "zumba", "rogue fitness", "beachbody", "p90x", "fitbit", "strava",
    "gatorade", "red bull", "monster energy",
    # office and tech
    "microsoft", "powerpoint", "outlook 365", "linkedin", "google", "gmail",
    "salesforce", "chatgpt", "openai", "iphone", "starbucks", "dunkin",
    "coca cola", "post it note",
    # entertainment and sport
    "disney", "marvel", "star wars", "harry potter", "hogwarts", "pokemon",
    "nintendo", "super mario", "barbie", "lego", "batman", "superman",
    "spiderman", "spider man", "dunder mifflin", "the office tv", "game of thrones",
    "taylor swift", "swiftie", "nfl", "nba", "mlb", "nhl", "ufc", "wwe",
    "super bowl", "olympics", "olympic games",
    "lets get ready to rumble",
)

AMBIGUOUS: tuple[str, ...] = (
    "excel", "slack", "zoom", "teams", "outlook", "apple", "amazon", "monster",
    "puma", "champion", "rogue", "target", "onesie", "bubble wrap", "jacuzzi",
    "velcro", "yeti", "carhartt", "stanley", "swole patrol", "beast mode",
)
