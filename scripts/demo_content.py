"""
The posts, comments, likes and bookmarks that scripts/seed_demo_data.py
creates (Phase 3). The texts are the ones both apps' fake data showed, with
their authors mapped to the seeded accounts; "hours_ago" spreads them over
the last few days so the feed looks alive on the day you seed it.

Each post has a stable `key`: the seed turns it into a fixed clientId
(uuid5), so running the seed twice finds the post instead of copying it.
"""

POSTS = [
    # --- from the Android app (FakeFeedApiService) ---
    {"key": "android-1", "author": "maya_chen", "hours_ago": 0.2, "image": "https://images.unsplash.com/photo-1516321318423-f06f85e504b3",
     "content": "Shipping small, well-tested slices keeps product work calm. Today I am sketching the offline feed cache before the API surface gets locked. #android"},
    {"key": "android-2", "author": "omar_malik", "hours_ago": 1, "image": None,
     "content": "A good social feed needs rhythm: readable cards, quick actions, and just enough visual density to keep scanning effortless. #design"},
    {"key": "android-3", "author": "nadia_khan", "hours_ago": 3, "image": None,
     "content": "Offline-first is not just resilience. It changes how fast the product feels because the UI can trust local data first."},
    {"key": "android-4", "author": "alex_morgan", "hours_ago": 8, "image": "https://images.unsplash.com/photo-1497366811353-6870744d04b2",
     "content": "Clean architecture works best when it protects change without hiding simple ideas behind ceremony. #android"},
    {"key": "android-5", "author": "maya_chen", "hours_ago": 24, "image": None,
     "content": "A ViewModel should feel almost boring: immutable state out, clear intent functions in, no UI toolkit leakage."},
    {"key": "android-6", "author": "omar_malik", "hours_ago": 48, "image": None,
     "content": "Placeholder states are part of the product. Empty, loading, and error screens deserve the same care as the happy path. #design"},
    # --- from the iOS app (feed_posts.json) ---
    {"key": "ios-p1", "author": "ada", "hours_ago": 2, "image": "https://picsum.photos/seed/connecthub1/600/400",
     "content": "Just shipped the first pass of our analytical engine scheduler. Turns out the hardest part isn't the loops — it's naming them. 😅"},
    {"key": "ios-p2", "author": "grace_hopper", "hours_ago": 4, "image": None,
     "content": "Reminder: the most dangerous phrase in the language is “we've always done it this way.” Refactor boldly."},
    {"key": "ios-p3", "author": "alan_turing", "hours_ago": 6, "image": "https://picsum.photos/seed/connecthub3/600/400",
     "content": "Spent the morning teaching my test suite to distinguish a real bug from a flaky one. We are not so different, it and I. #testing"},
    {"key": "ios-p4", "author": "katherine_johnson", "hours_ago": 10, "image": None,
     "content": "Double-checked the trajectory math by hand again. The computer was right this time — but I still sleep better having verified it."},
    {"key": "ios-p5", "author": "linus", "hours_ago": 14, "image": None,
     "content": "Reviewed 47 pull requests today. 46 were fine. You know which one this post is about."},
    {"key": "ios-p6", "author": "ada", "hours_ago": 20, "image": "https://picsum.photos/seed/connecthub6/600/400",
     "content": "Poetry and mathematics are the same discipline wearing different clothes. Change my mind."},
    {"key": "ios-p7", "author": "grace_hopper", "hours_ago": 30, "image": None,
     "content": "Found an actual moth in the logs today. Debugging is a proud and ancient tradition. 🦟 #debugging"},
    {"key": "ios-p8", "author": "alan_turing", "hours_ago": 36, "image": None,
     "content": "A model that can imitate anyone is still not anyone. Keep that in mind as the demos get shinier."},
    {"key": "ios-p9", "author": "katherine_johnson", "hours_ago": 44, "image": "https://picsum.photos/seed/connecthub9/600/400",
     "content": "Mentored two new engineers this week. The best return on investment in this whole industry is patience."},
    {"key": "ios-p10", "author": "linus", "hours_ago": 54, "image": None,
     "content": "Good taste in code is mostly just caring about the person who reads it next. Often that person is you."},
    {"key": "ios-p11", "author": "ada", "hours_ago": 62, "image": None,
     "content": "The engine can only do what we know how to order it to perform. The imagination is the bottleneck, as always."},
    {"key": "ios-p12", "author": "grace_hopper", "hours_ago": 70, "image": "https://picsum.photos/seed/connecthub12/600/400",
     "content": "Shipped a nanosecond visualization for the new hires — a 30cm wire. Suddenly everyone cares about latency. 😄"},
    {"key": "ios-p13", "author": "alan_turing", "hours_ago": 80, "image": None,
     "content": "We can only see a short distance ahead, but we can see plenty there that needs to be done."},
    {"key": "ios-p14", "author": "katherine_johnson", "hours_ago": 90, "image": None,
     "content": "Like everyone else, I like to learn something new every day. Today it was a new SwiftData predicate trick. #ios"},
    {"key": "ios-p15", "author": "linus", "hours_ago": 100, "image": "https://picsum.photos/seed/connecthub15/600/400",
     "content": "Cache invalidation, naming things, and off-by-one errors. Anyway, welcome to ConnectHub. #connecthub"},
    # --- one by the demo account, with a mention and a hashtag ---
    {"key": "demo-1", "author": "demo", "hours_ago": 0.5, "image": None,
     "content": "Hello ConnectHub! Thanks @maya_chen and @ada for the warm welcome. #connecthub"},
]  # fmt: skip

# (post key, author handle, minutes after the post, text) - the iOS app's comments.
COMMENTS = [
    ("ios-p1", "grace_hopper", 10, "Naming is the second-hardest problem in computer science. Congrats on the ship!"),
    ("ios-p1", "alan_turing", 25, "What did you land on for the loop names in the end?"),
    ("ios-p1", "katherine_johnson", 40, "The image is stunning too. 🏔️"),
    ("ios-p2", "ada", 15, "Framing this and putting it above my desk."),
    ("ios-p2", "linus", 30, "Counterpoint: sometimes we've always done it that way because it works."),
    ("ios-p2", "grace_hopper", 45, "@linus fair — but measure it before you defend it. 😄"),
    ("ios-p3", "katherine_johnson", 20, "Flaky tests are just non-determinism you haven't named yet."),
    ("ios-p3", "ada", 35, "Retry-with-backoff is not a fix, it's a coping mechanism."),
    ("ios-p5", "ada", 12, "We all know which PR. We've all written which PR."),
    ("ios-p5", "grace_hopper", 28, "Approved with 12 comments, as tradition demands."),
    ("ios-p10", "alan_turing", 50, "“Often that person is you” hits harder every year."),
    ("android-1", "omar_malik", 5, "The offline cache sketch looks great. Ship it!"),
    ("demo-1", "maya_chen", 3, "Welcome aboard! 👋"),
]  # fmt: skip

# Who likes which posts (handle -> post keys).
LIKES = {
    "demo": ["android-1", "ios-p1", "ios-p5", "ios-p15"],
    "maya_chen": ["android-2", "android-3", "ios-p1", "demo-1"],
    "omar_malik": ["android-1", "android-5", "ios-p7"],
    "nadia_khan": ["android-1", "android-4", "ios-p9"],
    "alex_morgan": ["android-1", "android-3", "ios-p5"],
    "ada": ["ios-p2", "ios-p7", "ios-p12", "demo-1"],
    "grace_hopper": ["ios-p1", "ios-p5", "ios-p6"],
    "alan_turing": ["ios-p1", "ios-p2", "ios-p11"],
    "katherine_johnson": ["ios-p3", "ios-p9", "ios-p12"],
    "linus": ["ios-p5", "ios-p7", "ios-p10"],
}

BOOKMARKS = {
    "demo": ["ios-p10", "android-3"],
}
