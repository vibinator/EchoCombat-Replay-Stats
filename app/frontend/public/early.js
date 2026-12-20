// Starts the data requests a page is certain to make while its code is still downloading (2026-11-16): the answers are
// then waiting when the page asks (api.ts, takeEarly). A plain file, not inline: the site's Content-Security-Policy
// allows no inline scripts. The addresses must be exactly the ones api.ts builds; one that is never asked for is only
// a wasted request. An answer this tab has already saved is not asked for (a reload shows it at once).
(function () {
  // the visitor's theme before anything is on the screen (same choice as App.tsx useTheme, which sets it again)
  try {
    var theme = localStorage.getItem("echovr-theme");
    if (theme !== "light" && theme !== "dark") theme = matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
    document.documentElement.dataset.theme = theme;
  } catch (e) {
    /* no storage: dark until the page has run */
  }
  // the opened page's own code (a few KB), asked for now instead of once the main script has run. The list of files per
  // page is written into index.html by the build (vite.config.ts, pageFiles); the addresses mirror the routes in App.tsx
  try {
    var route = location.pathname, page =
      route === "/matches" ? "MatchesPage" : /^\/matches\/./.test(route) ? "MatchPage" :
      route === "/players" ? "PlayersPage" : /^\/players\/./.test(route) ? "PlayerPage" :
      route === "/leaderboard" ? "LeaderboardPage" : /^\/(challenges?|achievements)(\/|$)/.test(route) ? "AchievementsPage" :
      /^\/combat\/./.test(route) ? "CombatPage" : route === "/console" ? "ConsolePage" : route === "/cloud" ? "CloudPage" :
      route === "/profile" ? "ProfilePage" : route === "/permissions" ? "PermissionsPage" : "";
    var list = document.getElementById("page-files");
    ((page && list && JSON.parse(list.textContent)[page]) || []).forEach(function (href) {
      var link = document.createElement("link");
      link.rel = "modulepreload";
      link.crossOrigin = "";
      link.href = href;
      document.head.appendChild(link);
    });
  } catch (e) {
    /* the page loads its code the usual way */
  }
  var saved = {}; // addresses whose answer this tab has kept (api.ts: "echovr:<build>:<address>" in sessionStorage)
  try {
    for (var i = 0; i < sessionStorage.length; i++) {
      var key = sessionStorage.key(i) || "";
      if (key.indexOf("echovr:") === 0) saved[key.slice(key.indexOf(":", 7) + 1)] = true;
    }
  } catch (e) {
    /* no storage: go on */
  }
  var path = location.pathname, plain = !location.search, m;
  var params = new URLSearchParams(location.search), get = function (name) { return params.get(name) || ""; };
  // an admin asks for their own version of the answers with hidden stats (api.ts forViewer, same pattern and cookie)
  var admin = /(?:^|;\s*)echovr_admin=1(?:;|$)/.test(document.cookie);
  var view = /^\/api\/(overview|leaderboard(\/stats|\/overview)?|players\/compare\/[^/?]+|players\/[^/?]+(\/trends|\/companions)?)(\?|$)/;
  var early = (window.__early = {});

  function start(p) {
    return fetch(p, { headers: { "X-EchoVR": "1" } });
  }
  function ask() {
    [].forEach.call(arguments, function (p) {
      if (admin && view.test(p)) p += (p.indexOf("?") < 0 ? "?" : "&") + "view=admin";
      if (saved[p] || early[p]) return;
      early[p] = start(p);
      early[p].catch(function () {});
    });
  }
  // Asked for only when another answer says the page will want it (a copy of that one is read, the page reads the
  // original). Not wanted: the promise fails, and api.ts asks by itself should the page want it after all.
  function askIf(first, wanted, p) {
    if (!early[first] || early[p]) return;
    early[p] = early[first].then(function (res) { return res.clone().json(); }).then(function (answer) {
      if (!wanted(answer)) throw new Error("not wanted");
      return start(p);
    });
    early[p].catch(function () {});
  }
  function loggedIn(me) { return !!me.user; }
  function loggedOut(me) { return !me.user; }
  function megaPublic(w) { return !!w.mega_public; }
  // the same query string as api.ts query(): empty values are left out, the order is kept
  function query(pairs) {
    var q = new URLSearchParams();
    pairs.forEach(function (x) { if (x[1] !== "") q.set(x[0], x[1]); });
    q = q.toString();
    return q ? "?" + q : "";
  }

  ask("/api/auth/me", "/api/challenges", "/api/health", "/api/overview/processing");
  if (path === "/") {
    ask("/api/overview", "/api/overview/latest", "/api/challenges/highlights", "/api/overview/activity?bucket=day", "/api/overview/players-seen?range=7d&anchor=now",
      "/api/overview/last-match", "/api/overview/live", "/api/combat/leaderboard?stat=kills&period=7d&min_games=1&offset=0&limit=15",
      "/api/combat/leaderboard?stat=mvp&period=7d&min_games=1&offset=0&limit=15");
  } else if (path === "/matches" && plain) {
    ask("/api/matches/summary", "/api/matches?with_players=true&limit=24&offset=0");
  } else if ((m = /^\/matches\/(\d+)$/.exec(path))) {
    ask("/api/matches/" + m[1]);
    if (get("tab") === "timeline" || get("tab") === "playback") ask("/api/matches/" + m[1] + "/" + get("tab"));
    if (location.search === "?tab=heatmap") ask("/api/matches/" + m[1] + "/heatmap?mode=team&cell=0.1");
  } else if (path === "/players") {
    ask("/api/players" + query([["q", get("q")], ["limit", 50]]));
  } else if ((m = /^\/players\/(?:[^/]+\/)?(\d+)$/.exec(path)) && !/[?&](period|map)=/.test(location.search)) {
    ask("/api/players/" + m[1] + "?period=all", "/api/players/" + m[1] + "/trends?bucket=month", "/api/combat/players/" + m[1] + "?period=all", "/api/players/" + m[1] + "/achievements");
    askIf("/api/challenges", megaPublic, "/api/arena/player/" + m[1]);
    askIf("/api/auth/me", loggedOut, "/api/players/" + m[1] + "/bio"); // logged in: the per-visitor one, and the pins
    askIf("/api/auth/me", loggedIn, "/api/profiles/" + m[1]);
    askIf("/api/auth/me", loggedIn, "/api/profiles/" + m[1] + "/pins");
  } else if (path === "/leaderboard" && get("board") === "combat") {
    ask("/api/combat/awards", "/api/combat/summary", "/api/combat/stats", "/api/combat/matches?limit=15&offset=0",
      "/api/combat/leaderboard" + query([["stat", get("stat") || "kills"], ["period", get("period") || "all"], ["map", get("map")],
        ["min_games", get("min_games") || 3], ["offset", get("offset") || 0], ["limit", 25]]));
  } else if (path === "/leaderboard" && plain) {
    ask("/api/leaderboard/overview?period=all&min_games=10", "/api/leaderboard/stats");
  } else if (path === "/leaderboard" && get("stat") && get("view") !== "records") {
    var stat = get("stat") === "challenges" ? "achievements" : get("stat");
    ask("/api/leaderboard/stats", "/api/leaderboard/gear",
      "/api/leaderboard" + query([["stat", stat], ["period", get("period") || "all"], ["map", get("map")], ["mode", get("mode")],
        ["min_games", get("min_games") || 10], ["offset", get("offset") || 0], ["limit", 50], ["weapon", get("weapon")], ["ordnance", get("ordnance")],
        ["tacmod", get("tacmod")], ["compare", stat !== "achievements"], ["sort", get("sort") === stat ? "" : get("sort")]]));
  } else if ((m = /^\/challenges(?:\/(?:[^/]+\/)?(\d+))?$/.exec(path)) && !get("player")) {
    ask("/api/achievements");
    if (m[1]) {
      ask("/api/players/" + m[1] + "/achievements");
      askIf("/api/challenges", megaPublic, "/api/arena/player/" + m[1]);
      askIf("/api/auth/me", loggedIn, "/api/profiles/" + m[1] + "/pins");
    } else {
      ask("/api/challenges/highlights", "/api/leaderboard/achievers?limit=10", "/api/achievements/recent");
      askIf("/api/challenges", megaPublic, "/api/arena/progress");
    }
    askIf("/api/auth/me", loggedIn, "/api/profiles/me");
  } else if ((m = /^\/combat\/([\w-]+)$/.exec(path))) {
    ask("/api/combat/matches/" + m[1]);
  }
})();
