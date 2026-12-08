// web/contexts.js: the host's part of pythia's contexts (lem/contexts.lem) in
// a browser, which the glui view of pythia's node server runs on its pages,
// for the root contexts and for a context's log
// (pythia/interaction/node/view.py). A page gives, on its <html> element,
// `data-facts`, the URL of its facts, JSON steps (src/lem/host.rs); and, for
// a log, `data-before`, `data-after` and `data-around`, the URLs of the rows
// before a line, after one and around one, `data-run`, the URL of a run's
// items, and `data-body`, the URL of an item's body, each with `{line}` or
// `{run}` in place of its line; `data-grow`, the URL of what the log gained
// since it had `{lines}` lines; `data-stars`, the URL that keeps its stars;
// and `data-pins`, the URL of its panel's pins; and, on each page,
// `data-store`, the URL of the settings that the server keeps for the view
// (pythia/interaction/node/store.py). The compiled program and glui's themes
// are beside this script, in compiled/. A page of the node server's also
// gives what its tabs need (tabs()): `data-index`, the URL of the index's
// facts; `data-tab`, of a context's tab, with `{id}`; `data-log` and
// `data-home`, the addresses of a context's page and the index's; and, for a
// log, `data-open`, its number. It shows the page in glui's widgets
// (src/glui/glui.js), with a tab for the index and for each context open, the
// strip of them at the top (lem/tabs.lem), where the page names them, in the
// look and the theme that its bar chooses, which the server keeps, and the
// browser too; a log from its end, or, in a tab, from where the session left
// it (the program's Restore), with every run folded or every run open, as the
// bar's Runs says (Opening), with its panel beside it, or not, as the bar's
// Panel says (Aside), and with an assistant's messages as Markdown writes
// them, or as written, as the bar's Text says (Formatting). It answers the
// program's LoadBefore(line) and LoadAfter(line) with rows, or with
// EarlierFailed(line, why) or LaterFailed(line, why); its LoadAround(line)
// with rows, or a status that says why not; its LoadRun(run) with the run's
// items, or with RunFailed(run, why); and its Load(line) with the item's
// body, or with Failed(line, why). Every few seconds, while the page shows,
// it asks what a log gained, or an index's facts anew, and tells the program
// what changed; for a log whose page has its end, with its new rows, at once.
// With the node's wiki, a page also gives `data-wiki`, the address of a page
// of the wiki's, with `{path}`, and `data-wfacts`, the URL of its facts;
// `data-wfound` and `data-wdiff`, of a search's and of a change's diff;
// `data-wtabs`, of the wiki's tabs that the server keeps; and, for a page of
// the wiki's, `data-wopen`, its name. A tab of the wiki's runs the wiki's
// program (lem/wiki.lem), with its panel always beside it, as wide as a
// log's, and asks for its facts anew every few seconds, as the index does; it
// goes from page to page, which the browser's history keeps, and its Back and
// Forward go through (tabs()). A log's page goes to the line or the turn that
// its address's #L12 or #turn-3 names, as a jump does.
// Like lem.js, it's a plain script that defines one global, `contexts`, and
// it starts itself on a page that gives `data-facts`.
var contexts = (function () {
  "use strict";

  // Themes, each [name, what the menu calls it], the first the default.
  // The Native look is always used; the Log look is deprecated and hidden.
  var THEMES = [
    ["dark", "dark"],
    ["light", "light"]
  ];
  // How often a page asks what changed, while it shows.
  var EVERY_MS = 4000;
  // Whether a log's runs fold, the default, or open, all at once.
  var RUNS = [
    ["folded", "folded"],
    ["open", "open"]
  ];
  // Whether a log's panel, of its starred lines and its turns, hides, the
  // default, or shows beside it.
  var PANEL = [
    ["hidden", "hidden"],
    ["shown", "shown"]
  ];
  // Whether each part of a log's panel, its starred lines and its turns, is
  // open, the default, or folded, by its arrow.
  var SECTION = [
    ["open", "open"],
    ["folded", "folded"]
  ];
  // Whether an assistant's messages show as Markdown writes them, the
  // default, or as written.
  var TEXT = [
    ["markdown", "markdown"],
    ["plain", "plain"]
  ];
  // Whether the navigation sidebar starts expanded or collapsed.
  var SIDEBAR = [
    ["open", "expanded"],
    ["collapsed", "collapsed"]
  ];
  // State-dot filter pills for the contexts index: [hue, label, css hue].
  var STATE_PILLS = [
    ["all", "All", null],
    ["Green", "Active", "green"],
    ["Yellow", "Waiting", "yellow"],
    ["Orange", "Retrying", "orange"],
    ["Red", "Error", "red"],
    ["Gray", "Idle", "gray"]
  ];
  // The tabs that the session keeps, as words of the store's (store.py):
  // the open tabs' words, oldest first, a context's its number and a wiki
  // tab's w and its number's size, as w1; and the word of the one shown, 0
  // for the index. A log's page opens its context's tab, by its number.
  var TABS = /^(w?[1-9][0-9]{0,8}(-w?[1-9][0-9]{0,8})*)?$/;
  var TAB = /^(0|w?[1-9][0-9]{0,8})$/;
  var OPENS = /^[1-9][0-9]{0,8}$/;
  // The panel's width, in pixels, as its edge was dragged, or "" for as
  // contexts.css says; and the least it may be.
  var WIDTH = /^([1-9][0-9]{1,3})?$/;
  var NARROWEST = 180;
  // Where a log's tab was left, which the session keeps for each tab open,
  // as `at-N`, a word of the store's: the line of its first row on the
  // screen, or its end; for PLACES tabs at most, as a scroll settles, once
  // it has been still for SETTLE_MS.
  var PLACE = /^(end|[1-9][0-9]{0,8})$/;
  var PLACES = 16;
  var SETTLE_MS = 500;
  // The wiki's tabs that the session keeps (wiki-tabs, store.py), at most;
  // the pages back, and forward, in each's history, at most; and the bytes
  // that they take, at most, which the farthest pages of the longest
  // history give up first.
  var WIKI_TABS = 16;
  var WIKI_HISTORY = 50;
  var WIKI_BYTES = 15 * 1024;

  // Shows a page of a compiled program, contexts.lem's, in a view in
  // `o.root`, and is its host:
  //
  // - o.get(url, done) fetches JSON, and calls done(null, value), or
  //   done(why, null) if it can't, later rather than at once;
  // - o.facts is the URL of the page's facts; o.before, o.after and
  //   o.around, the URLs of the rows before a line, after one and around
  //   one, with {line}; o.run, the
  //   URL of a run's items, with {run}; and o.body, the URL of an item's
  //   body, with {line}; each null for the index;
  // - o.status(text, wrong), if given, hears how it went: how long the
  //   page took to show, and what went wrong;
  // - o.keep(update), if given, runs update(), which shows what came, rows
  //   or a run's items or a body, or what a log gained, keeping what's on
  //   the screen in place, or a screen at the log's end at its end; and
  //   o.shown(), if given, hears that the page's facts are shown;
  // - o.opening, for a log, says whether every run opens, as an Opening
  //   fact from the start, o.aside whether its panel shows, as an Aside
  //   fact, and o.formatting whether an assistant's messages show as
  //   Markdown writes them, as a Formatting fact, each of which the bar
  //   changes later (boot);
  // - o.sections, for a log, says whether each part of its panel is open,
  //   {starred, turns}, as a Sections fact; and o.keep_sections(starred,
  //   turns), if given, hears what the program asks to keep of them
  //   (KeepSections), which the host changes in every log (boot);
  // - o.grow, for a log, is the URL of what it gained since it had {lines}
  //   lines; and o.every(tick), if given, calls tick() every few seconds
  //   while the page shows, when a log asks what it gained, and an index its
  //   facts anew, one request at a time. What a log gained is steps; what
  //   an index's facts gained and lost, the host works out. Should either
  //   fail, the page says why, and asks no more. A log that grew, whose
  //   page has its end, asks for its new rows too, as the program's
  //   LoadAfter would, and shows them with what it gained, at once;
  // - o.stars, for a log, is the URL that keeps a star, set or cleared, and
  //   o.post(url, value, done) sends it JSON, and calls done(null), or
  //   done(why): the program's Star(line, on) changes Stars on the page at
  //   once, and then in the server's store; one that can't be kept is
  //   taken back, and the page says why; and, for the index, the program's
  //   KeepRoot(to, label, tags) sends a context's label and tags to `to`,
  //   the tags as words, in lowercase, after which the page asks for its
  //   facts anew, at once;
  // - o.recipes, if given, are the recipes that the view draws with, in
  //   place of glui's (glui.recipes);
  // - o.pins, for a log, is the URL of its panel's pins, which the page
  //   asks for anew once a star is kept, one request at a time: the Pin
  //   facts that come take the place of those before. Should they fail, the
  //   page says why.
  // - o.found, for a page of the wiki's (lem/wiki.lem), is the URL of what a
  //   search found, with {text}, which the program's Search(text) asks for:
  //   what comes takes the place of what the last search found, but for an
  //   answer to a search older than the last asked for, which is dropped;
  //   one that can't come says why, as SearchFailed(query, why). And o.diff
  //   is the URL of a change's diff, with {id}, which the program's
  //   LoadDiff(id) asks for, as a body is, failing as DiffFailed(id, why).
  //
  // It asks for rows, a run's items, or a body, once while they're coming,
  // and again when the program asks again after they failed; meanwhile the
  // run or the entry no longer says why. What can't come, or what the
  // program refuses, fails, which the run, the entry or the end of the rows
  // says, as does what the host's answer says failed. Gives the view.
  function start(o) {
    var status = o.status || function () {};
    var keep =
      o.keep ||
      function (update) {
        update();
      };
    var runtime = new glem.Runtime(new glem.Program(o.program));
    // What the program asks for, by its effect: where it comes from; the
    // field that names it, in the effect and in the fact that says it
    // failed; that fact; and why steps that aren't a list are wrong.
    var asks = {
      LoadBefore: { url: o.before, field: "line", failed: "EarlierFailed", wrong: "its rows aren't a list of steps" },
      LoadAfter: { url: o.after, field: "line", failed: "LaterFailed", wrong: "its rows aren't a list of steps" },
      LoadAround: { url: o.around, field: "line", failed: null, wrong: "its rows aren't a list of steps" },
      LoadRun: { url: o.run, field: "run", failed: "RunFailed", wrong: "its items aren't a list of steps" },
      Load: { url: o.body, field: "line", failed: "Failed", wrong: "its body isn't a list of steps" },
      LoadFull: {
        url: typeof o.body === "string" ? o.body + "/full" : null,
        field: "line",
        failed: "FullFailed",
        wrong: "its full body isn't a list of steps"
      },
      LoadDiff: { url: o.diff, field: "id", failed: "DiffFailed", wrong: "its diff isn't a list of steps" }
    };
    // What's coming, and what failed, with its fact's fields, each by its
    // fact's name and the value that names it.
    var loading = new Set();
    var failed = new Map();
    // Why the program refused the host's last change, or null.
    var refused = null;
    // Whether the page's facts are shown; how many lines a log has, as the
    // host last said (Length), or null; an index's facts, as they last came,
    // by their text; whether a request for what changed is out; and whether
    // the page still asks.
    var log = typeof o.grow === "string";
    var ready = false;
    var length = null;
    var facts = null;
    var asking = false;
    var live = true;
    // Whether to ask what changed once more, as soon as the request that's
    // out is back.
    var soon = false;
    // The lines starred, as the page shows them (Stars); the panel's pins,
    // as they last came, by their text; whether a request for them is out;
    // and whether to ask again once it's back, as a star was kept meanwhile.
    var starred = new Set();
    var pins = new Map();
    var pinning = false;
    var again = false;
    // The text of the wiki's search asked for last, and what it found, as
    // the page shows it, by its text.
    var sought = null;
    var found = new Map();
    var host = {
      effects: function (effects) {
        effects.forEach(function (effect) {
          if (effect.name === "Star") {
            star(effect.fields.line, effect.fields.on);
            return;
          }
          if (effect.name === "KeepRoot") {
            keepRoot(effect.fields.to, effect.fields.label, effect.fields.tags);
            return;
          }
          if (effect.name === "KeepSections") {
            if (o.keep_sections) {
              o.keep_sections(effect.fields.starred, effect.fields.turns);
            }
            return;
          }
          if (effect.name === "Search") {
            search(effect.fields.text);
            return;
          }
          var ask = asks[effect.name];
          if (ask !== undefined) {
            load(ask, effect.fields[ask.field]);
          }
        });
      },
      error: function (message) {
        refused = message;
        status("error: " + message, true);
      }
    };
    var view = o.recipes ? new glem.View(runtime, o.root, o.recipes, host, glui.state) : glui.view(runtime, o.root, host);
    var settings = [];
    if (typeof o.opening === "boolean") {
      settings.push(["+", "Opening", { open: o.opening }]);
    }
    if (typeof o.aside === "boolean") {
      settings.push(["+", "Aside", { shown: o.aside }]);
    }
    if (typeof o.formatting === "boolean") {
      settings.push(["+", "Formatting", { markdown: o.formatting }]);
    }
    if (typeof o.sections === "object" && o.sections !== null) {
      settings.push(["+", "Sections", { starred: o.sections.starred, turns: o.sections.turns }]);
    }
    if (settings.length > 0) {
      view.update(settings);
    }

    // Sets or clears the star of line `line`: on the page at once, and then
    // in the server's store, if there's one. One that can't be kept is
    // taken back, and the page says why.
    function star(line, on) {
      if (starred.has(line) === on) {
        return;
      }
      var change = function (set) {
        if (set) {
          starred.add(line);
        } else {
          starred.delete(line);
        }
        view.update([[set ? "+" : "-", "Stars", { line: line }]]);
      };
      change(on);
      if (typeof o.stars === "string" && o.post) {
        o.post(o.stars, { line: line, on: on }, function (why) {
          if (why !== null) {
            if (starred.has(line) === on) {
              change(!on);
            }
            status("couldn't keep the star: " + why, true);
            return;
          }
          pin();
        });
      }
    }

    // Keeps a context's label and tags at `url`, as KeepRoot gives them: the
    // tags apart by spaces or commas, in lowercase, once each; then asks for
    // the index's facts anew, at once. What can't be kept, the page says why.
    function keepRoot(url, label, tags) {
      if (!o.post) {
        return;
      }
      var words = [];
      tags
        .toLowerCase()
        .split(/[\s,]+/)
        .forEach(function (word) {
          if (word !== "" && words.indexOf(word) < 0) {
            words.push(word);
          }
        });
      o.post(url, { label: label, tags: words }, function (why) {
        if (why !== null) {
          status("couldn't keep the label and tags: " + why, true);
          return;
        }
        if (asking) {
          soon = true;
        } else {
          tick();
        }
      });
    }

    // Asks for the panel's pins anew, as a star was kept: one request at a
    // time, and once more if another star was kept meanwhile.
    function pin() {
      if (typeof o.pins !== "string") {
        return;
      }
      if (pinning) {
        again = true;
        return;
      }
      pinning = true;
      o.get(o.pins, function (why, steps) {
        pinning = false;
        if (why === null && !Array.isArray(steps)) {
          why = "they aren't a list of steps";
        }
        if (why === null) {
          var now = byText(steps);
          var change = changed(pins, now);
          refused = null;
          if (change.length > 0) {
            view.update(change);
          }
          why = refused;
          if (why === null) {
            pins = now;
          }
        }
        if (why !== null) {
          status("couldn't load the starred lines: " + why, true);
        }
        if (again) {
          again = false;
          pin();
        }
      });
    }

    // What was asked for, `value`, fails: the turn or the entry says why;
    // or, for what has no fact to say so, the page.
    function fail(ask, value, why) {
      if (ask.failed === null) {
        status("couldn't load the rows around line " + value + ": " + why, true);
        return;
      }
      var fields = { why: why };
      fields[ask.field] = value;
      failed.set(ask.failed + " " + value, fields);
      view.update([["+", ask.failed, fields]]);
    }

    function load(ask, value) {
      var name = ask.url + " " + value;
      if (ask.url === null || ask.url === undefined || loading.has(name)) {
        return;
      }
      loading.add(name);
      var gone = ask.failed + " " + value;
      if (failed.has(gone)) {
        view.update([["-", ask.failed, failed.get(gone)]]);
        failed.delete(gone);
      }
      o.get(ask.url.split("{" + ask.field + "}").join(encodeURIComponent(String(value))), function (why, steps) {
        loading.delete(name);
        if (why === null && !Array.isArray(steps)) {
          why = ask.wrong;
        }
        if (why !== null) {
          fail(ask, value, why);
          return;
        }
        refused = null;
        keep(function () {
          view.update(steps);
        });
        if (refused !== null) {
          fail(ask, value, refused);
          return;
        }
        // What the answer says failed, as a change's diff can, goes before
        // the program asks again, as what fails here does.
        steps.forEach(function (step) {
          var fields = step[2];
          if (step[0] === "+" && step[1] === ask.failed && fields !== null && typeof fields === "object" && fields[ask.field] === value) {
            failed.set(gone, fields);
          }
        });
      });
    }

    // A search of the wiki's, for `text`, as the program asks for it (Search):
    // what the host found takes the place of what the last search found, or
    // why it couldn't search does (SearchFailed); an answer to a search older
    // than the last asked for is dropped.
    function search(text) {
      if (typeof o.found !== "string") {
        status("couldn't search: this page has no search", true);
        return;
      }
      sought = text;
      var show = function (why, steps) {
        if (text !== sought) {
          return;
        }
        if (why === null && !Array.isArray(steps)) {
          why = "what it found isn't a list of steps";
        }
        var failure = function (reason) {
          return byText([["+", "SearchFailed", { query: text, why: reason }]]);
        };
        var now = why === null ? byText(steps) : failure(why);
        refused = null;
        view.update(changed(found, now));
        if (refused !== null) {
          now = failure(refused);
          refused = null;
          view.update(changed(found, now));
        }
        if (refused === null) {
          found = now;
        }
      };
      o.get(o.found.split("{text}").join(encodeURIComponent(text)), show);
    }

    o.get(o.facts, function (why, steps) {
      if (why === null && !Array.isArray(steps)) {
        why = "its facts aren't a list of steps";
      }
      if (why !== null) {
        status("couldn't load the page: " + why, true);
        return;
      }
      refused = null;
      var began = Date.now();
      view.update(steps);
      if (refused === null) {
        status(steps.length + " facts, shown in " + (Date.now() - began) + " ms", false);
        ready = true;
        steps.forEach(function (step) {
          if (step[0] === "+" && step[1] === "Stars") {
            starred.add(step[2].line);
          } else if (step[0] === "+" && step[1] === "Pin") {
            pins.set(JSON.stringify([step[1], step[2]]), step);
          }
        });
        length = lengthOf(steps, length);
        facts = log ? null : byText(steps);
        if (!log && o.on_facts) {
          o.on_facts(steps, view);
        }
        if (o.shown) {
          o.shown();
        }
      }
    });

    // The line after which a log's new rows start, if `steps`, what it
    // gained, make it longer, and the page has its end: its rows reach the
    // length that it had (the program's Last), and aren't coming already;
    // else null, as for a length that isn't a number, which the program
    // refuses.
    function grownEnd(steps) {
      var now = lengthOf(steps, length);
      var prog = view.runtime.prog.lem;
      var r = prog.rel("Last");
      if (typeof asks.LoadAfter.url !== "string" || typeof now !== "number" || !(now > length) || r < 0) {
        return null;
      }
      var last = view.runtime.lem.relFacts(r);
      var mine = last.length === 1 && last[0].tuple[0] === length;
      return mine && !loading.has(asks.LoadAfter.url + " " + length) ? length : null;
    }

    // Asks what changed, unless a request is out, or the page isn't shown
    // yet, or asks no more. A log that grew, whose page has its end, asks
    // for its new rows too, before it shows either, and then shows both in
    // one task: else the rows' end would show as missing in between, with
    // its marker, until the program asked for them, and a screen at the
    // log's end would move down a line, and back. Rows that can't come leave
    // them to the program, which asks for them as it does for any.
    function tick() {
      if (asking || !live || !ready || (log && length === null)) {
        return;
      }
      var url = log ? o.grow.split("{lines}").join(String(length)) : o.facts;
      asking = true;
      o.get(url, function (why, steps) {
        if (why === null && !Array.isArray(steps)) {
          why = "what changed isn't a list of steps";
        }
        var end = why === null && log ? grownEnd(steps) : null;
        if (end === null) {
          took(why, steps, null, null);
          return;
        }
        var name = asks.LoadAfter.url + " " + end;
        loading.add(name);
        o.get(asks.LoadAfter.url.split("{line}").join(String(end)), function (lost, rows) {
          loading.delete(name);
          took(why, steps, lost === null && Array.isArray(rows) ? rows : null, end);
        });
      });
    }

    // Shows what changed, `steps`, or says why it couldn't come (tick); and
    // a log's new rows after line `end`, `rows`, if they came, in the same
    // task. Rows that the program refuses fail as when it asks for them.
    function took(why, steps, rows, end) {
      asking = false;
      var change = why === null && !log ? changed(facts, byText(steps)) : steps;
      if (why === null && change.length > 0) {
        refused = null;
        if (log) {
          var lost = null;
          keep(function () {
            view.update(change);
            if (refused === null && rows !== null) {
              view.update(rows);
              lost = refused;
              refused = null;
            }
          });
          if (lost !== null) {
            fail(asks.LoadAfter, end, lost);
          }
        } else {
          view.update(change);
        }
        why = refused;
      }
      if (why !== null) {
        live = false;
        status("live updates stopped: " + why, true);
        return;
      }
      if (log) {
        length = lengthOf(steps, length);
      } else {
        facts = byText(steps);
        if (o.on_facts) {
          o.on_facts(steps, view);
        }
      }
      if (soon) {
        soon = false;
        tick();
      }
    }
    if (o.every) {
      o.every(tick);
    }
    return view;
  }

  // A page of tabs (V3): the index's tab, a tab for each root context
  // that's open, and, with a wiki, a tab for each of its pages that's open
  // (W1d), each a view of its program (start) in an element of its own, in
  // o.holder, which only the tab shown shows; and their strip, a view of the
  // strip's program (lem/tabs.lem) in o.strip. A wiki tab goes from page to
  // page, with a history of its own: the strip knows it by a number below
  // 0, and the session by its word, w and the number without its minus, as
  // w1 for -1.
  // It takes:
  //
  // - o.program and o.strip_program, the compiled programs; and, with a
  //   wiki, o.wiki_program, the wiki's;
  // - o.index, the URL of the index's facts; o.tab, the URL of a context's
  //   tab, with {id}, which gives its title and its log's URLs as JSON
  //   (pythia/interaction/node/view.py); o.log, the address of a
  //   context's page, with {id}, and o.home, the index's, which a click on
  //   a link to either, without a modifier key, shows in its tab instead;
  // - with a wiki, o.wiki, the address of a page of the wiki's, with
  //   {path}, and o.wfacts, the URL of a page's facts, with {path}; and
  //   o.wfound and o.wdiff, which start() takes as o.found and o.diff;
  // - o.get, o.post and o.status, as start() takes them;
  // - o.settings(), what a log's tab starts with: {opening, aside,
  //   formatting, sections}; and o.keep_sections, as start() takes it;
  // - o.kept, the tabs that the session kept, {tabs: words, tab: word,
  //   places: {number: line or "end"}, wiki: {word: {page, back,
  //   forward}}}, a context's word its number, and a wiki tab's history
  //   its pages back, the nearest last, and forward, the nearest first;
  //   o.open, the number of the tab to show at first, if a page names one,
  //   with o.jump, {line} or {turn}, if its address says where; or o.wopen,
  //   the page of the wiki's to show at first: in the tab that has it, if
  //   one does, else in a new one. o.keep_tabs(words, shown) keeps the tabs
  //   anew as they change, and o.keep_wiki(tabs) the wiki's, as o.kept.wiki
  //   has them;
  // - o.at(tab), where the tab shown is: the line of its first row on the
  //   screen (placeOf), "end", or null if it can't say; and
  //   o.keep_place(n, at), which keeps that for tab n, or forgets it, with
  //   null. A tab that the session kept a line for goes back to it, as the
  //   program's Restore does, once its facts are shown, when it first shows;
  //   the rest start at their end;
  // - o.title(text), o.address(url, state) and o.showing(tab) follow the tab
  //   shown, its window's title, its page's address, with what the
  //   browser's history keeps of it, and the tab itself; o.push(url, state)
  //   keeps a wiki tab's move to another page in the browser's history, as a
  //   page of its own; o.top() and o.go(top), its scroll, which each tab
  //   keeps, and o.end(), a log's end, where it starts; o.keep(root,
  //   update), as start()'s keep, for the tab shown.
  //
  // In a wiki tab, a click on a link to another page of the wiki's takes the
  // tab there; with Cmd or Ctrl, or the middle button, a new tab opens there,
  // behind, or shown, with Shift too. A click on a link to a context's log
  // opens its tab, or shows it, at the line or the turn that the link names,
  // #L12 or #turn-3, as a jump does; with Cmd or Ctrl, behind, or shown, with
  // Shift too. In another tab, a click on a link to a page of the wiki's,
  // without a modifier key, shows the tab that has it, or opens one.
  //
  // Gives {open(n, show, place), wiki(page, show), show(n), close(n),
  // move(n, m), go(n, page), popped(state), shown(), each(f), tick(),
  // settle()}: tick() asks the tab shown what changed, as only it asks;
  // settle(), which the host calls as a scroll settles, keeps where the tab
  // shown is, if that changed; and popped(state), as the browser goes back
  // or forward, shows the tab that its history says, a wiki tab at its page.
  function tabs(o) {
    var doc = o.holder.ownerDocument;
    var places = o.kept.places || {};
    var all = new Map();
    var order = [];
    var rank = 0;
    var current = null;
    var ready = false;
    // The number of the next wiki tab, below every other's.
    var next = -1;
    var strip = glui.view(new glem.Runtime(new glem.Program(o.strip_program)), o.strip, {
      effects: function (effects) {
        effects.forEach(function (effect) {
          if (effect.name === "Show") {
            show(effect.fields.n);
          } else if (effect.name === "Close") {
            close(effect.fields.n);
          } else if (effect.name === "Move") {
            move(effect.fields.n, effect.fields.to);
          }
        });
      },
      error: function (message) {
        o.status("error: " + message, true);
      }
    });

    function fact(tab) {
      return { n: tab.n, title: tab.title, rank: tab.rank };
    }

    // A tab's word, as the session keeps it; and the number of a word, or
    // null.
    function word(n) {
      return n < 0 ? "w" + -n : String(n);
    }
    function numbered(text) {
      var found = /^(w?)(0|[1-9][0-9]{0,8})$/.exec(String(text));
      if (found === null || (found[1] === "w" && found[2] === "0")) {
        return null;
      }
      return found[1] === "w" ? -Number(found[2]) : Number(found[2]);
    }

    // A page of the wiki's: its title in the strip; and its path in a URL,
    // each of its parts encoded.
    function titled(page) {
      return page + " \u00b7 wiki";
    }
    function pathOf(page) {
      return page.split("/").map(encodeURIComponent).join("/");
    }

    // A tab's address, and what the browser's history keeps of it where it
    // is: its number; for a wiki tab, its page too, and how far back in its
    // history that is.
    function ordered() {
      return order.map(function (n) {
        return all.get(n);
      });
    }

    function notifyTabs() {
      if (o.on_tabs) {
        o.on_tabs(ordered(), current);
      }
    }

    function addressOf(tab) {
      if (tab.n === 0) {
        return o.home;
      }
      return tab.wiki ? o.wiki.split("{path}").join(pathOf(tab.page)) : o.log.split("{id}").join(String(tab.n));
    }
    function stateOf(tab) {
      return tab.wiki ? { tab: tab.n, page: tab.page, at: tab.back.length } : { tab: tab.n };
    }

    // glui's recipes, with a window that keeps the document's title the
    // tab shown's.
    function recipes(tab) {
      var all = glui.recipes();
      var window_ = all.Window;
      all.Window = function (w, view) {
        var made = window_(w, view);
        var update = made.update;
        made.update = function () {
          update();
          tab.heading = w.fields.title;
          o.title(current === null ? tab.heading : current.heading || current.title);
        };
        return made;
      };
      return all;
    }

    // The tab's view, of the URLs that `urls` gives.
    function begin(tab, urls) {
      var settings = o.settings();
      var log = tab.n !== 0;
      tab.view = start({
        root: tab.root,
        program: o.program,
        recipes: recipes(tab),
        opening: log ? settings.opening : undefined,
        aside: log ? settings.aside : undefined,
        formatting: log ? settings.formatting : undefined,
        sections: log ? settings.sections : undefined,
        keep_sections: o.keep_sections,
        facts: urls.facts,
        before: urls.before || null,
        after: urls.after || null,
        around: urls.around || null,
        run: urls.run || null,
        body: urls.body || null,
        grow: urls.grow || null,
        stars: urls.stars || null,
        pins: urls.pins || null,
        post: o.post,
        get: o.get,
        status: o.status,
        on_facts: log ? null : function (steps, view) {
          if (o.on_index) {
            o.on_index(steps, tab, view);
          }
        },
        every: function (tick) {
          tab.tick = tick;
        },
        keep: function (update) {
          if (tab === current) {
            o.keep(tab.root, update);
          } else {
            update();
          }
        },
        shown: function () {
          tab.ready = true;
          if (!log) {
            return;
          }
          if (tab === current) {
            o.end();
            restore(tab);
          } else {
            tab.place = "end";
          }
        }
      });
    }

    // Shows wiki tab `tab`'s page: a view of the wiki's program, anew, in
    // place of the page's that it showed, whose answers, if more come, go
    // nowhere, and whose observer (glem's View) stops.
    function visit(tab) {
      var made = ++tab.made;
      if (tab.view !== null && tab.view.observer) {
        tab.view.observer.disconnect();
      }
      while (tab.root.childNodes.length > 0) {
        tab.root.removeChild(tab.root.childNodes[0]);
      }
      var root = doc.createElement("div");
      tab.root.appendChild(root);
      tab.ready = false;
      tab.tick = null;
      tab.heading = null;
      tab.view = start({
        root: root,
        program: o.wiki_program,
        recipes: recipes(tab),
        facts: o.wfacts.split("{path}").join(pathOf(tab.page)),
        found: o.wfound,
        diff: o.wdiff,
        post: o.post,
        get: function (url, done) {
          o.get(url, function (why, value) {
            if (tab.made === made) {
              done(why, value);
            }
          });
        },
        status: o.status,
        every: function (tick) {
          tab.tick = tick;
        },
        keep: function (update) {
          if (tab === current) {
            o.keep(tab.root, update);
          } else {
            update();
          }
        },
        shown: function () {
          tab.ready = true;
        }
      });
    }

    // Sends the tab what the program goes to, once: the line that the
    // session kept for it (Restore), or the line or the turn that a link
    // named (Jump, Visit).
    function restore(tab) {
      if (tab.restore !== null) {
        var message = tab.restore;
        tab.restore = null;
        tab.view.send(message);
      }
    }

    // Keeps where the tab shown is, a log's, as the host says, if that
    // changed, once its facts are shown, and it has gone back to where it
    // was, as it then has.
    function settle() {
      if (current === null || current.n <= 0 || !current.ready) {
        return;
      }
      var at = o.at(current);
      if (at !== null && at !== current.at) {
        current.at = at;
        o.keep_place(current.n, at);
      }
    }

    // Opens tab `n`, the index's if it's 0, if it isn't open; and shows it,
    // with `andShow`. A context's tab asks for its URLs first; one that
    // can't come closes, and the page says why. With `place`, {line} or
    // {turn}, a context's tab goes there, as a jump does, once its facts are
    // shown and it shows.
    function open(n, andShow, place) {
      var tab = all.get(n);
      if (tab === undefined) {
        tab = { n: n, wiki: false, rank: rank++, title: n === 0 ? "Index" : String(n), heading: null, root: doc.createElement("div"), view: null, tick: null, place: null, ready: false, restore: null, at: null };
        // Where the session left it, only as the page starts.
        if (n !== 0 && Object.prototype.hasOwnProperty.call(places, n)) {
          tab.at = places[n];
          tab.restore = typeof places[n] === "number" ? ["Restore", places[n]] : null;
          delete places[n];
        }
        tab.root.setAttribute("hidden", "");
        o.holder.appendChild(tab.root);
        all.set(n, tab);
        order.push(n);
        strip.update([["+", "Open", fact(tab)]]);
        if (n === 0) {
          begin(tab, { facts: o.index });
        } else {
          o.get(o.tab.split("{id}").join(String(n)), function (why, urls) {
            if (all.get(n) !== tab) {
              return;
            }
            if (why === null && (urls === null || typeof urls !== "object" || typeof urls.facts !== "string")) {
              why = "its tab isn't one";
            }
            if (why !== null) {
              o.status("couldn't open context " + n + ": " + why, true);
              close(n);
              return;
            }
            if (typeof urls.title === "string" && urls.title !== tab.title) {
              var was = fact(tab);
              tab.title = urls.title;
              strip.update([
                ["-", "Open", was],
                ["+", "Open", fact(tab)]
              ]);
              notifyTabs();
            }
            begin(tab, urls);
          });
        }
        if (!andShow) {
          keep();
        }
        notifyTabs();
      }
      if (n !== 0 && place) {
        tab.restore = typeof place.line === "number" ? ["Jump", place.line] : ["Visit", place.turn];
        if (tab === current && tab.ready) {
          restore(tab);
        }
      }
      if (andShow) {
        show(n);
      }
      return tab;
    }

    // Opens a tab of the wiki's at page `page`, as number `n`, below 0, if
    // it's given and free, else as the next, with the history `back` and
    // `forward`, if they're given; and shows it, with `andShow`.
    function wiki(page, andShow, n, back, forward) {
      if (!o.wiki_program) {
        return null;
      }
      if (typeof n !== "number" || n >= 0 || all.has(n)) {
        n = next;
      }
      next = Math.min(next, n - 1);
      var tab = { n: n, wiki: true, page: page, back: back || [], forward: forward || [], rank: rank++, title: titled(page), heading: null, root: doc.createElement("div"), view: null, tick: null, place: null, ready: false, restore: null, at: null, made: 0 };
      tab.root.setAttribute("hidden", "");
      o.holder.appendChild(tab.root);
      all.set(n, tab);
      order.push(n);
      strip.update([["+", "Open", fact(tab)]]);
      visit(tab);
      keepWiki();
      if (andShow) {
        show(n);
      } else {
        keep();
      }
      notifyTabs();
      return tab;
    }

    // The first wiki tab at page `page`, or null.
    function holding(page) {
      var found = null;
      order.forEach(function (n) {
        var tab = all.get(n);
        if (found === null && tab.wiki && tab.page === page) {
          found = tab;
        }
      });
      return found;
    }

    // Wiki tab `tab` shows page `page`, from its top; and the strip says so.
    function moved(tab, page) {
      var was = fact(tab);
      tab.page = page;
      tab.title = titled(page);
      tab.place = null;
      strip.update([
        ["-", "Open", was],
        ["+", "Open", fact(tab)]
      ]);
      visit(tab);
      if (tab === current) {
        o.go(0);
        o.title(tab.title);
      }
      notifyTabs();
    }

    // Takes wiki tab `n` to page `page`, as a click on a link does: the page
    // that it showed goes back in its history, WIKI_HISTORY pages at most,
    // and the pages forward of it go; the browser's history keeps the move,
    // if the tab shows. To the page that it shows, it shows it anew.
    function go(n, page) {
      var tab = all.get(n);
      if (tab === undefined || !tab.wiki) {
        return;
      }
      if (page === tab.page) {
        moved(tab, page);
        return;
      }
      tab.back.push(tab.page);
      if (tab.back.length > WIKI_HISTORY) {
        tab.back.shift();
      }
      tab.forward = [];
      moved(tab, page);
      if (tab === current) {
        o.push(addressOf(tab), stateOf(tab));
      }
      keepWiki();
    }

    // Shows where the browser's history goes back, or forward, to, `state`,
    // as show() and go() keep it: a wiki tab goes through its own history to
    // the page there; a tab closed since opens again.
    function popped(state) {
      if (state === null || typeof state !== "object" || typeof state.tab !== "number" || numbered(word(state.tab)) !== state.tab) {
        return;
      }
      var n = state.tab;
      var tab = all.get(n);
      if (n >= 0) {
        open(n, true);
        return;
      }
      if (typeof state.page !== "string" || state.page === "") {
        return;
      }
      if (tab === undefined) {
        wiki(state.page, true, n);
        return;
      }
      var at = typeof state.at === "number" && state.at >= 0 && Math.floor(state.at) === state.at ? state.at : tab.back.length;
      var page = tab.page;
      while (tab.back.length > at) {
        tab.forward.unshift(page);
        page = tab.back.pop();
      }
      while (tab.back.length < at && tab.forward.length > 0) {
        tab.back.push(page);
        page = tab.forward.shift();
      }
      if (page !== state.page) {
        // Its history was cut since: the browser's has the page.
        page = state.page;
      }
      if (page !== tab.page) {
        moved(tab, page);
      }
      show(n);
      keepWiki();
    }

    // Shows tab `n`, if it's open: where it was, as the tab shown before
    // keeps its place.
    function show(n) {
      var tab = all.get(n);
      if (tab === undefined || tab === current) {
        return;
      }
      if (current !== null) {
        settle();
        current.place = o.top();
        current.root.setAttribute("hidden", "");
      }
      current = tab;
      tab.root.removeAttribute("hidden");
      if (tab.restore !== null && tab.ready) {
        o.end();
        restore(tab);
      } else if (tab.place === "end") {
        o.end();
      } else {
        o.go(tab.place === null ? 0 : tab.place);
      }
      strip.update([["+", "Shown", { n: n }]]);
      o.title(tab.heading || tab.title);
      o.address(addressOf(tab), stateOf(tab));
      o.showing(tab);
      if (tab.tick !== null) {
        tab.tick();
      }
      keep();
      notifyTabs();
    }

    // Closes tab `n`, but the index's: then the next shows, if it showed,
    // or the one before.
    function close(n) {
      var tab = all.get(n);
      if (n === 0 || tab === undefined) {
        return;
      }
      var at = order.indexOf(n);
      all.delete(n);
      order.splice(at, 1);
      if (tab.root.parentNode !== null) {
        tab.root.parentNode.removeChild(tab.root);
      }
      strip.update([["-", "Open", fact(tab)]]);
      if (tab.wiki) {
        tab.made++;
      } else {
        o.keep_place(n, null);
      }
      if (tab === current) {
        current = null;
        show(order[Math.min(at, order.length - 1)]);
      }
      keep();
      if (tab.wiki) {
        keepWiki();
      }
      notifyTabs();
    }

    // Moves tab `n` to where tab `m` is: after it, if it was before it, or
    // before it, if it was after; the index stays first. The tabs' ranks
    // follow their order.
    function move(n, m) {
      var from = order.indexOf(n);
      var to = order.indexOf(m);
      if (n === 0 || m === 0 || from < 0 || to < 0 || from === to) {
        return;
      }
      order.splice(from, 1);
      order.splice(to, 0, n);
      var steps = [];
      order.forEach(function (k, at) {
        var tab = all.get(k);
        if (tab.rank !== at) {
          steps.push(["-", "Open", fact(tab)]);
          tab.rank = at;
          steps.push(["+", "Open", fact(tab)]);
        }
      });
      strip.update(steps);
      keep();
      notifyTabs();
    }

    function keep() {
      if (ready) {
        o.keep_tabs(
          order
            .filter(function (n) {
              return n !== 0;
            })
            .map(word),
          current === null ? "0" : word(current.n)
        );
      }
    }

    // Keeps the wiki's tabs, each by its word, with its page and its
    // history, WIKI_TABS of them at most, in WIKI_BYTES at most: the
    // farthest page of the history that takes the most bytes goes first,
    // the longer way of it; then, with no history left, the tab first in
    // order.
    function keepWiki() {
      if (!ready || !o.keep_wiki) {
        return;
      }
      var kept = {};
      var words = [];
      order.forEach(function (n) {
        var tab = all.get(n);
        if (tab.wiki) {
          words.push(word(n));
          kept[word(n)] = { page: tab.page, back: tab.back.slice(), forward: tab.forward.slice() };
        }
      });
      while (words.length > WIKI_TABS) {
        delete kept[words.shift()];
      }
      var weight = function (w) {
        return bytes(JSON.stringify(kept[w].back)) + bytes(JSON.stringify(kept[w].forward));
      };
      while (words.length > 0 && bytes(JSON.stringify(kept)) > WIKI_BYTES) {
        var most = words[0];
        words.forEach(function (w) {
          if (weight(w) > weight(most)) {
            most = w;
          }
        });
        var one = kept[most];
        if (one.back.length + one.forward.length === 0) {
          delete kept[words.shift()];
        } else if (one.back.length >= one.forward.length) {
          one.back.shift();
        } else {
          one.forward.pop();
        }
      }
      o.keep_wiki(kept);
    }

    // The number of a context whose page `href` is, 0 for the index's, or
    // null.
    function numberOf(href) {
      if (href === null) {
        return null;
      }
      if (href === o.home) {
        return 0;
      }
      var parts = o.log.split("{id}");
      if (href.length <= parts[0].length + parts[1].length || href.indexOf(parts[0]) !== 0 || href.slice(href.length - parts[1].length) !== parts[1]) {
        return null;
      }
      var id = href.slice(parts[0].length, href.length - parts[1].length);
      return /^[1-9][0-9]{0,8}$/.test(id) ? Number(id) : null;
    }

    // Where a link, `href`, goes: the number of the context whose page it
    // is, 0 for the index's, and the line or the turn that its mark names
    // (markOf), as {n, place}; or null.
    function placeAt(href) {
      var hash = href === null ? -1 : href.indexOf("#");
      var n = numberOf(hash < 0 ? href : href.slice(0, hash));
      return n === null ? null : { n: n, place: hash < 0 ? null : markOf(href.slice(hash)) };
    }

    // The page of the wiki's whose address `href` is, or null: the server
    // names its start page.
    function wikiPageOf(href) {
      if (!o.wiki_program || href === null) {
        return null;
      }
      var parts = o.wiki.split("{path}");
      var path = href.split("#")[0];
      if (path.indexOf(parts[0]) !== 0 || path.length < parts[0].length + parts[1].length || path.slice(path.length - parts[1].length) !== parts[1] || path.indexOf("?") >= 0) {
        return null;
      }
      var page;
      try {
        page = decodeURIComponent(path.slice(parts[0].length, path.length - parts[1].length)).replace(/^\/+|\/+$/g, "");
      } catch (e) {
        return null;
      }
      return page === "" ? null : page;
    }

    // The tab that holds element `e`, or null.
    function holderOf(e) {
      while (e && e.parentNode !== o.holder) {
        e = e.parentNode;
      }
      var found = null;
      all.forEach(function (tab) {
        if (e && tab.root === e) {
          found = tab;
        }
      });
      return found;
    }

    // A click on a link, as the comment above says; else the browser does
    // as it does.
    function clicked(event) {
      var middle = event.type === "auxclick";
      if (event.defaultPrevented || event.altKey || (middle ? event.button !== 1 : event.button > 0)) {
        return;
      }
      var e = event.target;
      while (e && e !== o.holder && !(e.nodeType === 1 && e.localName === "a")) {
        e = e.parentNode;
      }
      if (!e || e === o.holder) {
        return;
      }
      var href = e.getAttribute("href");
      var from = holderOf(e);
      var inWiki = from !== null && from.wiki;
      var modified = middle || event.metaKey || event.ctrlKey;
      var page = wikiPageOf(href);
      if (page !== null) {
        if (modified && inWiki) {
          event.preventDefault();
          wiki(page, event.shiftKey === true);
        } else if (!modified && !event.shiftKey) {
          event.preventDefault();
          if (inWiki) {
            go(from.n, page);
          } else {
            var has = holding(page);
            if (has !== null) {
              show(has.n);
            } else {
              wiki(page, true);
            }
          }
        }
        return;
      }
      var to = placeAt(href);
      if (to === null) {
        return;
      }
      if (modified && inWiki && to.n !== 0) {
        event.preventDefault();
        open(to.n, event.shiftKey === true, to.place);
      } else if (!modified && !event.shiftKey) {
        event.preventDefault();
        open(to.n, true, to.place);
      }
    }
    o.holder.addEventListener("click", clicked);
    o.holder.addEventListener("auxclick", clicked);

    open(0, false);
    var keptWiki = o.kept.wiki || {};
    var named = function (list) {
      return Array.isArray(list)
        ? list.filter(function (page) {
            return typeof page === "string" && page !== "";
          })
        : [];
    };
    (o.kept.tabs || []).forEach(function (w) {
      var n = numbered(w);
      if (n !== null && n > 0) {
        open(n, false);
      } else if (n !== null && n < 0) {
        var one = keptWiki[word(n)];
        if (one !== null && typeof one === "object" && typeof one.page === "string" && one.page !== "") {
          wiki(one.page, false, n, named(one.back).slice(-WIKI_HISTORY), named(one.forward).slice(0, WIKI_HISTORY));
        }
      }
    });
    var first = null;
    var opened = false;
    var wopen = typeof o.wopen === "string" ? o.wopen.replace(/^\/+|\/+$/g, "") : "";
    if (wopen !== "" && o.wiki_program) {
      var has = holding(wopen);
      opened = has === null;
      first = (opened ? wiki(wopen, false) : has).n;
    } else {
      var kept = numbered(o.kept.tab);
      first = typeof o.open === "number" ? o.open : kept !== null && all.has(kept) ? kept : 0;
      open(first, false, o.jump);
    }
    ready = true;
    show(first);
    if (opened) {
      keepWiki();
    }
    return {
      open: open,
      wiki: wiki,
      show: show,
      close: close,
      move: move,
      go: go,
      popped: popped,
      shown: function () {
        return current;
      },
      each: function (f) {
        all.forEach(f);
      },
      ordered: ordered,
      tick: function () {
        if (current !== null && current.tick !== null) {
          current.tick();
        }
      },
      settle: settle,
      strip: strip
    };
  }

  // The line or the turn that a link's mark names, #L12 or #turn-3, as the
  // wiki's links to a context's log do: {line} or {turn}; or null.
  function markOf(mark) {
    var line = /^#L([1-9][0-9]{0,11})$/.exec(mark);
    var turn = /^#turn-(0|[1-9][0-9]{0,11})$/.exec(mark);
    return line !== null ? { line: Number(line[1]) } : turn !== null ? { turn: Number(turn[1]) } : null;
  }

  // How many bytes `text` takes in UTF-8.
  function bytes(text) {
    var n = 0;
    for (var i = 0; i < text.length; i++) {
      var c = text.charCodeAt(i);
      if (c < 0x80) {
        n += 1;
      } else if (c < 0x800) {
        n += 2;
      } else if (c >= 0xd800 && c < 0xdc00 && i + 1 < text.length) {
        n += 4;
        i++;
      } else {
        n += 3;
      }
    }
    return n;
  }

  // The line of the first of a log's rows, `rows`, in order, that
  // `below(row)` says reaches below the screen's top, as far as rows say:
  // a message's, a compaction's or a run's, which the program's Restore goes
  // back to; past a turn's mark, the row after it. Or null, if none does.
  function placeOf(view, rows, below) {
    var low = firstBelow(rows, below);
    for (var i = low; i < rows.length; i++) {
      var w = view.elements.get(rows[i]);
      if (w !== undefined && Array.isArray(w.id) && (w.id[0] === "Said" || w.id[0] === "Ent" || w.id[0] === "RunBox")) {
        return w.id[1];
      }
    }
    return null;
  }

  // The index of the first of `rows`, in order, that `below(row)` says
  // reaches below the screen's top, by halves; or rows.length.
  function firstBelow(rows, below) {
    var low = 0;
    var high = rows.length;
    while (low < high) {
      var mid = (low + high) >> 1;
      if (below(rows[mid])) {
        high = mid;
      } else {
        low = mid + 1;
      }
    }
    return low;
  }

  // The length that steps say a log has, by their last Length fact, else
  // `was`.
  function lengthOf(steps, was) {
    steps.forEach(function (step) {
      if (step[0] === "+" && step[1] === "Length") {
        was = step[2].lines;
      }
    });
    return was;
  }

  // Steps that add facts, by their text.
  function byText(steps) {
    var all = new Map();
    steps.forEach(function (step) {
      all.set(JSON.stringify([step[1], step[2]]), step);
    });
    return all;
  }

  // What takes facts `was` to facts `now`, each by its text: those that went,
  // then those that came.
  function changed(was, now) {
    var steps = [];
    was.forEach(function (step, text) {
      if (!now.has(text)) {
        steps.push(["-", step[1], step[2]]);
      }
    });
    now.forEach(function (step, text) {
      if (!was.has(text)) {
        steps.push(step);
      }
    });
    return steps;
  }

  // Toggles CSS class `name` on element `el` (works in browsers and stand-in DOM).
  function setClass(el, name, on) {
    if (el.classList) {
      el.classList.toggle(name, on);
      return;
    }
    var raw = el.getAttribute("class") || "";
    var list = raw === "" ? [] : raw.split(/\s+/);
    var at = list.indexOf(name);
    if (on && at < 0) {
      list.push(name);
    } else if (!on && at >= 0) {
      list.splice(at, 1);
    }
    el.setAttribute("class", list.join(" "));
  }

  // Extracts live index metadata (contexts, activity hues, remote nodes) from
  // index fact steps for the sidebar and client-side index filtering.
  function summarizeIndex(steps) {
    var contextsMap = new Map();
    var activities = new Map();
    var nodes = [];
    var counts = { all: 0, Green: 0, Yellow: 0, Orange: 0, Red: 0, Gray: 0 };
    var localCount = 0;
    var nodeCounts = new Map();
    (steps || []).forEach(function (step) {
      if (!Array.isArray(step) || step[0] !== "+") {
        return;
      }
      var kind = step[1];
      var f = step[2] || {};
      if (kind === "Activity" && typeof f.id === "string") {
        activities.set(f.id, f.hue || "Gray");
      } else if (kind === "Context" && typeof f.id === "string") {
        var node = typeof f.node === "string" ? f.node : "";
        var search = [f.id, f.label || "", f.title || "", f.model || "", f.tags || "", node].join(" ").toLowerCase();
        contextsMap.set(f.id, { id: f.id, node: node, search: search, hue: "Gray" });
        if (node === "") {
          localCount++;
        } else {
          nodeCounts.set(node, (nodeCounts.get(node) || 0) + 1);
        }
      } else if (kind === "Node" && typeof f.name === "string") {
        nodes.push({
          name: f.name,
          title: typeof f.title === "string" ? f.title : "",
          reached: Boolean(f.reached),
          to: typeof f.to === "string" ? f.to : "",
          count: 0
        });
      }
    });
    contextsMap.forEach(function (ctx, id) {
      var hue = activities.has(id) ? activities.get(id) : "Gray";
      ctx.hue = hue;
      counts.all++;
      if (Object.prototype.hasOwnProperty.call(counts, hue)) {
        counts[hue]++;
      }
    });
    nodes.forEach(function (node) {
      node.count = nodeCounts.get(node.name) || 0;
    });
    return { contexts: contextsMap, counts: counts, nodes: nodes, localCount: localCount };
  }

  // Applies text + state-dot filter to a rendered index view without modifying
  // lem's facts. Returns { shown, total, active }.
  function applyIndexFilter(view, meta, filter) {
    if (!view || !meta) {
      return { shown: 0, total: 0, active: false };
    }
    var query = (filter && typeof filter.text === "string" ? filter.text : "").trim().toLowerCase();
    var hue = filter && typeof filter.hue === "string" ? filter.hue : "all";
    var active = query !== "" || hue !== "all";
    var matchedIds = new Set();
    var matchedByNode = new Map();
    meta.contexts.forEach(function (ctx, id) {
      var ok = (hue === "all" || ctx.hue === hue) && (query === "" || ctx.search.indexOf(query) >= 0);
      if (ok) {
        matchedIds.add(id);
        matchedByNode.set(ctx.node, (matchedByNode.get(ctx.node) || 0) + 1);
      }
    });
    var matchedByGroup = new Map();
    var matchedUntagged = 0;
    view.elements.forEach(function (w, el) {
      if (Array.isArray(w.id) && w.id[0] === "Ctx") {
        var g = w.id[1];
        var c = w.id[2];
        var visible = !active || matchedIds.has(c);
        setClass(el, "contexts-filtered-out", !visible);
        if (visible) {
          if (g !== "") {
            matchedByGroup.set(g, (matchedByGroup.get(g) || 0) + 1);
          } else {
            var ctx = meta.contexts.get(c);
            if (!ctx || ctx.node === "") {
              matchedUntagged++;
            }
          }
        }
      }
    });
    view.elements.forEach(function (w, el) {
      if (Array.isArray(w.id) && w.id[0] === "Editor") {
        setClass(el, "contexts-filtered-out", active && !matchedIds.has(w.id[1]));
      } else if (Array.isArray(w.id) && w.id[0] === "TagRow") {
        setClass(el, "contexts-filtered-out", active && !(matchedByGroup.get(w.id[1]) > 0));
      } else if (Array.isArray(w.id) && w.id[0] === "UntaggedRow") {
        setClass(el, "contexts-filtered-out", active && matchedUntagged === 0);
      } else if (Array.isArray(w.id) && w.id[0] === "NodeRow") {
        var nodeName = w.id[1];
        var has = (matchedByNode.get(nodeName) || 0) > 0 || (hue === "all" && query !== "" && nodeName.toLowerCase().indexOf(query) >= 0);
        setClass(el, "contexts-filtered-out", active && !has);
      }
    });
    return { shown: matchedIds.size, total: meta.contexts.size, active: active };
  }

  // In a browser.

  // This script's URL, which only its first run knows.
  var here = typeof document !== "undefined" && document.currentScript ? document.currentScript.src : null;

  // JSON from a URL, for start(): what fetch gives, or why it couldn't.
  function get(url, done) {
    fetch(url, { cache: "no-store", credentials: "same-origin" })
      .then(function (response) {
        if (!response.ok) {
          throw new Error(response.status + " " + response.statusText);
        }
        return response.json();
      })
      .then(
        function (value) {
          done(null, value);
        },
        function (error) {
          done(error instanceof Error ? error.message : String(error), null);
        }
      );
  }

  // Shows what came, by update(), keeping what's on the screen in place:
  // the first of the log's rows in `root` that shows stays where it is,
  // though rows come above it, or a run above it opens; but a screen at the
  // log's end stays at its end, as rows come after, so that it follows a
  // log that grows. The page's own scroll anchoring is off
  // (web/contexts.css), so that only this moves it.
  function keepRows(root, update) {
    var page = document.scrollingElement;
    if (page && page.scrollTop + page.clientHeight >= page.scrollHeight - 8) {
      update();
      page.scrollTop = page.scrollHeight;
      return;
    }
    var rows = page ? root.querySelectorAll(".g-box > .g-entry") : [];
    // The first row whose bottom is below the screen's top.
    var low = firstBelow(rows, function (row) {
      return row.getBoundingClientRect().bottom > 0;
    });
    var anchor = low < rows.length ? rows[low] : null;
    var top = anchor !== null ? anchor.getBoundingClientRect().top : 0;
    update();
    if (anchor !== null && anchor.isConnected) {
      page.scrollTop += anchor.getBoundingClientRect().top - top;
    }
  }

  // Sends JSON to the server's store, with the header that only the view's
  // scripts send (pythia/interaction/node/server.py): then done(null), or
  // done(why) if it couldn't.
  function keepIn(url, value, done) {
    fetch(url, {
      method: "POST",
      cache: "no-store",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Pythia-View": "1" },
      body: JSON.stringify(value)
    }).then(
      function (response) {
        done(response.ok ? null : response.status + " " + response.statusText);
      },
      function (error) {
        done(error instanceof Error ? error.message : String(error));
      }
    );
  }

  // A choice: `kept`, as the server's store keeps it, if it's one of
  // `choices`; else as the browser remembers it, if it lets the page; else
  // the first.
  function remembered(name, choices, kept) {
    var value = kept;
    var known = function () {
      return choices.some(function (choice) {
        return choice[0] === value;
      });
    };
    if (!known()) {
      try {
        value = window.localStorage.getItem("glui." + name);
      } catch (e) {
        value = null;
      }
    }
    return known() ? value : choices[0][0];
  }

  // The edge of a log's panel, which a drag with the pointer moves, to make
  // the panel wider or narrower, and a double click puts back, as the page
  // keeps it: in --contexts-panel, which contexts.css reads, from `width`,
  // pixels or "", and `keep(width)` as the drag ends.
  function edged(html, width, keep) {
    var edge = document.createElement("div");
    edge.setAttribute("class", "contexts-edge");
    edge.setAttribute("aria-hidden", "true");
    document.body.appendChild(edge);
    var set = function (px) {
      if (px === "") {
        html.style.removeProperty("--contexts-panel");
      } else {
        html.style.setProperty("--contexts-panel", px + "px");
      }
    };
    set(width);
    edge.addEventListener("pointerdown", function (event) {
      if (event.button !== 0) {
        return;
      }
      event.preventDefault();
      var panel = document.querySelector(".g-hud.g-top-right");
      var right = panel ? parseFloat(window.getComputedStyle(panel).right) || 0 : 0;
      var widest = Math.max(NARROWEST, Math.round(window.innerWidth * 0.7));
      var px = width;
      var move = function (e) {
        px = String(Math.max(NARROWEST, Math.min(widest, Math.round(window.innerWidth - right - e.clientX))));
        set(px);
      };
      var up = function () {
        edge.removeEventListener("pointermove", move);
        edge.removeEventListener("pointerup", up);
        edge.removeEventListener("pointercancel", up);
        edge.classList.remove("contexts-dragging");
        if (px !== width) {
          width = px;
          keep(px);
        }
      };
      edge.setPointerCapture(event.pointerId);
      edge.classList.add("contexts-dragging");
      edge.addEventListener("pointermove", move);
      edge.addEventListener("pointerup", up);
      edge.addEventListener("pointercancel", up);
    });
    edge.addEventListener("dblclick", function () {
      width = "";
      set("");
      keep("");
    });
  }

  // A word that the server's store keeps (`kept`), if it's one that
  // `pattern` takes; else as the browser remembers it, if it lets the page;
  // else "".
  function rememberedWord(name, pattern, kept) {
    var value = typeof kept === "string" ? kept : null;
    if (value === null || !pattern.test(value)) {
      try {
        value = window.localStorage.getItem("glui." + name);
      } catch (e) {
        value = null;
      }
    }
    return value !== null && pattern.test(value) ? value : "";
  }

  function remember(name, value) {
    try {
      window.localStorage.setItem("glui." + name, value);
    } catch (e) {
      // The page keeps the choice until it's left.
    }
  }

  // A menu of choices, in the bar, which calls `chosen` with the value
  // that's chosen. Returns the <select> element so it can stay synced.
  function menu(bar, label, choices, value, onChoose) {
    var wrap = document.createElement("label");
    var select = document.createElement("select");
    choices.forEach(function (choice) {
      var option = document.createElement("option");
      option.value = choice[0];
      option.textContent = choice[1];
      select.appendChild(option);
    });
    select.value = value;
    select.addEventListener("change", function () {
      onChoose(select.value);
    });
    wrap.appendChild(document.createTextNode(label + " "));
    wrap.appendChild(select);
    bar.appendChild(wrap);
    return select;
  }

  // The page: its settings, as the server's store keeps them, if it does;
  // then its bar, with the look's and the theme's menus and a line of
  // status; and the view.
  function boot() {
    var html = document.documentElement;
    var store = html.getAttribute("data-store");
    var wtabs = html.getAttribute("data-wtabs");
    var plain = function (why, value) {
      return why === null && value !== null && typeof value === "object" && !Array.isArray(value) ? value : {};
    };
    if (store === null) {
      show({});
      return;
    }
    get(store, function (why, kept) {
      if (wtabs === null) {
        show(plain(why, kept), store);
        return;
      }
      get(wtabs, function (lost, wiki) {
        show(plain(why, kept), store, plain(lost, wiki), wtabs);
      });
    });
  }

  // The page, with the settings that the store keeps (`kept`), and the URL
  // that keeps them anew, if there's one; and, with the node's wiki, the
  // wiki's tabs that the store keeps (`wikiKept`), and the URL that keeps
  // them anew.
  function show(kept, store, wikiKept, wikiStore) {
    var html = document.documentElement;
    // A page with `data-tab` shows tabs (tabs()), with the strip and the bar
    // on a line of their own at the top, the bar at its right however many
    // rows the tabs take (contexts.css); else one page, the bar over it.
    var tabbing = html.getAttribute("data-tab") !== null;
    var homeUrl = html.getAttribute("data-home") || "#";
    var plainUrl = html.getAttribute("data-plain");
    var hasWiki = html.getAttribute("data-wiki") !== null;
    var brandName = html.getAttribute("data-brand") || "pythia node";
    var bar = document.createElement("nav");
    // The bar's settings, in a menu that its button, a trigram, unfolds
    // below it, with a line of status at its end; and, in the bar, what went
    // wrong, if something did, whole in its tooltip.
    var menus = document.createElement("details");
    var button = document.createElement("summary");
    var settings = document.createElement("div");
    var line = document.createElement("span");
    var alarm = document.createElement("span");
    var root = document.createElement("div");
    var stripRoot = document.createElement("div");
    var top = null;
    var sidebarEl = null;
    var sidebarBody = null;
    var settingsPage = null;
    var settingsOpen = false;
    bar.setAttribute("class", "contexts-bar");
    bar.setAttribute("aria-label", "View settings");
    root.setAttribute("class", "contexts-page");
    menus.setAttribute("class", "contexts-menus");
    button.textContent = "\u22ef";
    button.setAttribute("title", "Display settings");
    button.setAttribute("aria-label", "Display settings");
    settings.setAttribute("class", "contexts-menu");
    menus.appendChild(button);
    menus.appendChild(settings);
    bar.appendChild(alarm);
    bar.appendChild(menus);
    line.setAttribute("class", "contexts-status");
    alarm.setAttribute("class", "contexts-status contexts-wrong");
    // A click elsewhere folds the menu, and so does Escape in it.
    document.addEventListener("click", function (event) {
      if (menus.open && !menus.contains(event.target)) {
        menus.open = false;
      }
    });
    menus.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && menus.open) {
        menus.open = false;
        button.focus();
      }
    });
    function makeBrand(href) {
      var a = document.createElement("a");
      a.setAttribute("class", "contexts-brand");
      a.setAttribute("href", href);
      a.setAttribute("title", brandName);
      var d = document.createElement("span");
      d.setAttribute("class", "g-dot g-hue-green");
      d.setAttribute("aria-hidden", "true");
      var t = document.createElement("span");
      t.setAttribute("class", "contexts-brand-text");
      t.textContent = brandName;
      a.appendChild(d);
      a.appendChild(t);
      return a;
    }
    var setSidebarCollapsed = function () {};
    if (tabbing) {
      var shell = document.createElement("div");
      shell.setAttribute("class", "contexts-shell");
      sidebarEl = document.createElement("aside");
      sidebarEl.setAttribute("class", "contexts-sidebar");
      sidebarEl.setAttribute("aria-label", "Navigation");
      var sideHead = document.createElement("div");
      sideHead.setAttribute("class", "contexts-sidebar-head");
      var sideBrand = makeBrand(homeUrl);
      sideBrand.addEventListener("click", function (event) {
        if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
          event.preventDefault();
          openContextsHome();
        }
      });
      var collapseBtn = document.createElement("button");
      collapseBtn.setAttribute("type", "button");
      collapseBtn.setAttribute("class", "contexts-sidebar-toggle");
      collapseBtn.setAttribute("title", "Collapse navigation sidebar");
      collapseBtn.setAttribute("aria-label", "Collapse navigation sidebar");
      collapseBtn.textContent = "\u00ab";
      collapseBtn.addEventListener("click", function () {
        setSidebarCollapsed(true);
      });
      sideHead.appendChild(sideBrand);
      sideHead.appendChild(collapseBtn);
      sidebarBody = document.createElement("div");
      sidebarBody.setAttribute("class", "contexts-sidebar-body");
      sidebarEl.appendChild(sideHead);
      sidebarEl.appendChild(sidebarBody);

      var workspace = document.createElement("div");
      workspace.setAttribute("class", "contexts-workspace");
      top = document.createElement("header");
      top.setAttribute("class", "contexts-strip");
      var openBtn = document.createElement("button");
      openBtn.setAttribute("type", "button");
      openBtn.setAttribute("class", "contexts-strip-open");
      openBtn.setAttribute("title", "Show navigation sidebar");
      openBtn.setAttribute("aria-label", "Show navigation sidebar");
      openBtn.textContent = "\u2630";
      openBtn.addEventListener("click", function () {
        setSidebarCollapsed(false);
      });
      stripRoot.setAttribute("class", "contexts-tabs");
      top.appendChild(openBtn);
      top.appendChild(stripRoot);
      top.appendChild(bar);
      settingsPage = document.createElement("div");
      settingsPage.setAttribute("class", "contexts-settings");
      settingsPage.setAttribute("hidden", "");
      workspace.appendChild(top);
      workspace.appendChild(root);
      workspace.appendChild(settingsPage);
      shell.appendChild(sidebarEl);
      shell.appendChild(workspace);
      document.body.appendChild(shell);
      html.classList.add("contexts-tabbed");
      html.style.setProperty("--contexts-topbar", "36px");
    } else {
      document.body.appendChild(bar);
      document.body.appendChild(root);
    }
    // How tall the strip of tabs is, if there's one, under which a page's
    // title stays, and how tall the two are with the title of the page
    // shown, under which a row that goes to the top of the screen goes
    // (contexts.css): measured anew as either changes its size, or as the
    // window does, or another tab shows. The strip's height is rounded
    // down, so that the title goes under its last fraction of a pixel,
    // rather than leave a sliver between them that rows show through.
    var watched = typeof ResizeObserver === "function" ? new ResizeObserver(function () {
      heads();
    }) : null;
    var heads = function () {
      var strip = top !== null ? Math.floor(top.getBoundingClientRect().height) : 0;
      var holder = !tabbing ? root : shown !== null && shown.shown() !== null ? shown.shown().root : null;
      var title = settingsOpen && settingsPage !== null
        ? settingsPage.querySelector(".contexts-settings-head")
        : holder !== null ? holder.querySelector(".g-window > .g-row") : null;
      var head = title !== null ? Math.ceil(title.getBoundingClientRect().height) : 0;
      html.style.setProperty("--contexts-strip", strip + "px");
      html.style.setProperty("--contexts-head", strip + head + "px");
      if (watched !== null && title !== null) {
        watched.observe(title);
      }
    };
    if (watched !== null && top !== null) {
      watched.observe(top);
    }
    window.addEventListener("resize", heads);
    var settingsStatus = null;
    var status = function (text, wrong) {
      line.textContent = text;
      line.setAttribute("class", wrong ? "contexts-status contexts-wrong" : "contexts-status");
      alarm.textContent = wrong ? text : "";
      alarm.setAttribute("title", wrong ? text : "");
      if (settingsStatus !== null) {
        settingsStatus.textContent = text || "Ready.";
        setClass(settingsStatus, "contexts-wrong", Boolean(wrong));
      }
    };
    var theme = function (name) {
      get(new URL("compiled/theme-" + name + ".json", here).href, function (why, form) {
        if (why !== null) {
          status("couldn't load the " + name + " theme: " + why, true);
          return;
        }
        var it = new glem.Runtime(new glem.Program(form));
        it.tick(null);
        glui.paint(html, it.lem);
      });
    };
    var chosen = {
      theme: remembered("theme", THEMES, kept.theme),
      runs: remembered("runs", RUNS, kept.runs),
      panel: remembered("panel", PANEL, kept.panel),
      text: remembered("text", TEXT, kept.text),
      sidebar: remembered("sidebar", SIDEBAR, kept.sidebar),
      starred: remembered("starred", SECTION, kept.starred),
      turns: remembered("turns", SECTION, kept.turns),
      width: rememberedWord("width", WIDTH, kept.width),
      tabs: rememberedWord("tabs", TABS, kept.tabs),
      tab: rememberedWord("tab", TAB, kept.tab)
    };
    // Where each tab open was left, as the store keeps it, if it does.
    var places = {};
    var open_ = chosen.tabs === "" ? [] : chosen.tabs.split("-");
    open_.forEach(function (n) {
      var at = kept["at-" + n];
      if (typeof at === "string" && PLACE.test(at)) {
        chosen["at-" + n] = at;
        places[n] = at === "end" ? at : Number(at);
      }
    });
    // Settings that changed: the browser remembers them, and the server's
    // store keeps them all (keep), with where each tab was left.
    var keep = function () {
      if (store !== undefined) {
        keepIn(store, chosen, function (why) {
          if (why !== null) {
            status("couldn't keep the settings: " + why, true);
          }
        });
      }
    };
    var save = function (name, value) {
      chosen[name] = value;
      remember(name, value);
      keep();
    };
    // The wiki's tabs, as they change: the server's store keeps them, one
    // request at a time, and the latest after it, so that it ends with the
    // last.
    var wikiOut = false;
    var wikiNext = null;
    var keepWikiTabs = function (value) {
      if (wikiStore === undefined) {
        return;
      }
      if (wikiOut) {
        wikiNext = value;
        return;
      }
      wikiOut = true;
      keepIn(wikiStore, value, function (why) {
        wikiOut = false;
        if (why !== null) {
          status("couldn't keep the wiki's tabs: " + why, true);
        }
        if (wikiNext !== null) {
          var latest = wikiNext;
          wikiNext = null;
          keepWikiTabs(latest);
        }
      });
    };
    // The view, or the tabs, once the program has come; and whether the
    // page shows logs.
    var shown = null;
    var log = tabbing || html.getAttribute("data-run") !== null;
    // The tab shown, if the page has tabs; and the log shown, if one is, and
    // its view. A log's panel shows beside it, as contexts.css makes room
    // for it, and the buttons to its start and end show with it
    // (contexts-log); a page of the wiki's panel always shows
    // (contexts-wiki).
    var tabShown = function () {
      return tabbing && shown !== null ? shown.shown() : null;
    };
    var logShown = function () {
      if (!tabbing) {
        return log ? shown : null;
      }
      var tab = tabShown();
      return tab !== null && tab.n > 0 ? tab.view : null;
    };
    var aside = function (name) {
      var tab = tabShown();
      var now = !settingsOpen && (tabbing ? tab !== null && tab.n > 0 : log);
      var wiki = !settingsOpen && tab !== null && tab.wiki;
      html.classList.toggle("contexts-wiki", wiki);
      html.classList.toggle("contexts-aside", wiki || (now && name === "shown"));
      html.classList.toggle("contexts-log", now);
    };
    // Each view of a log, for a setting that changes.
    var logs = function (f) {
      if (shown === null) {
        return;
      }
      if (!tabbing) {
        f(shown);
        return;
      }
      shown.each(function (tab) {
        if (tab.n > 0 && tab.view !== null) {
          f(tab.view);
        }
      });
    };
    // Whether each part of a log's panel is open, as a Sections fact says
    // it; and what the program asks to keep of them (KeepSections), which
    // every log shows, and the browser and the server's store keep.
    var sections = function () {
      return { starred: chosen.starred === "open", turns: chosen.turns === "open" };
    };
    var keepSections = function (starred, turns) {
      var was = sections();
      if (was.starred === starred && was.turns === turns) {
        return;
      }
      chosen.starred = starred ? "open" : "folded";
      chosen.turns = turns ? "open" : "folded";
      remember("starred", chosen.starred);
      remember("turns", chosen.turns);
      keep();
      var now = sections();
      logs(function (view) {
        view.update([
          ["-", "Sections", was],
          ["+", "Sections", now]
        ]);
      });
    };
    var selects = {};
    var syncSelect = function (key, value) {
      (selects[key] || []).forEach(function (sel) {
        if (sel.value !== value) {
          sel.value = value;
        }
      });
    };
    var registerSelect = function (key, sel) {
      if (!selects[key]) {
        selects[key] = [];
      }
      selects[key].push(sel);
    };
    var applySetting = {
      theme: function (value) {
        save("theme", value);
        theme(value);
        syncSelect("theme", value);
      },
      runs: function (value) {
        var was = chosen.runs;
        logs(function (view) {
          view.update([
            ["-", "Opening", { open: was === "open" }],
            ["+", "Opening", { open: value === "open" }]
          ]);
        });
        save("runs", value);
        syncSelect("runs", value);
      },
      panel: function (value) {
        var was = chosen.panel;
        logs(function (view) {
          view.update([
            ["-", "Aside", { shown: was === "shown" }],
            ["+", "Aside", { shown: value === "shown" }]
          ]);
        });
        save("panel", value);
        aside(value);
        syncSelect("panel", value);
      },
      text: function (value) {
        var was = chosen.text;
        logs(function (view) {
          view.update([
            ["-", "Formatting", { markdown: was === "markdown" }],
            ["+", "Formatting", { markdown: value === "markdown" }]
          ]);
        });
        save("text", value);
        syncSelect("text", value);
      },
      sidebar: function (value) {
        save("sidebar", value);
        html.classList.toggle("contexts-sidebar-collapsed", value === "collapsed");
        syncSelect("sidebar", value);
        heads();
      }
    };
    setSidebarCollapsed = function (collapsed) {
      applySetting.sidebar(collapsed ? "collapsed" : "open");
    };
    registerSelect("theme", menu(settings, "Theme", THEMES, chosen.theme, applySetting.theme));
    if (log) {
      registerSelect("runs", menu(settings, "Runs", RUNS, chosen.runs, applySetting.runs));
      registerSelect("panel", menu(settings, "Panel", PANEL, chosen.panel, applySetting.panel));
      registerSelect("text", menu(settings, "Text", TEXT, chosen.text, applySetting.text));
    }
    if (plainUrl !== null) {
      var sep = document.createElement("div");
      sep.setAttribute("class", "contexts-menu-rule");
      settings.appendChild(sep);
      var plainLink = document.createElement("a");
      plainLink.setAttribute("href", plainUrl);
      plainLink.textContent = "Plain pages";
      settings.appendChild(plainLink);
    }
    settings.appendChild(line);

    // In-place Settings page (when tabbing + sidebar are active).
    var indexMeta = null;
    var indexView = null;
    var indexRoot = null;
    var indexFilter = { text: "", hue: "all" };
    var filterBar = null;
    var filterInput = null;
    var filterPills = null;
    var filterMeta = null;
    var filterClear = null;

    function ensureFilterBar(container) {
      if (filterBar === null) {
        filterBar = document.createElement("div");
        filterBar.setAttribute("class", "contexts-filter-bar");
        filterInput = document.createElement("input");
        filterInput.setAttribute("type", "search");
        filterInput.setAttribute("class", "contexts-filter-input");
        filterInput.setAttribute("placeholder", "Filter contexts by name, label, title, model, tag...");
        filterInput.setAttribute("aria-label", "Filter contexts");
        filterInput.addEventListener("input", function () {
          indexFilter.text = filterInput.value;
          refreshIndexFilter();
        });
        filterPills = document.createElement("div");
        filterPills.setAttribute("class", "contexts-state-pills");
        filterMeta = document.createElement("div");
        filterMeta.setAttribute("class", "contexts-filter-meta");
        filterBar.appendChild(filterInput);
        filterBar.appendChild(filterPills);
        filterBar.appendChild(filterMeta);
      }
      var win = container ? container.querySelector(".g-window") : null;
      var table = win ? win.querySelector(".g-table") : null;
      if (win && table && filterBar.parentNode !== win) {
        win.appendChild(filterBar);
      }
    }

    function refreshIndexFilter() {
      if (!indexView || !indexMeta || !indexRoot) {
        return;
      }
      ensureFilterBar(indexRoot);
      if (filterBar !== null) {
        if (indexMeta.contexts.size === 0) {
          filterBar.setAttribute("hidden", "");
        } else {
          filterBar.removeAttribute("hidden");
        }
      }
      var res = applyIndexFilter(indexView, indexMeta, indexFilter);
      if (filterPills !== null) {
        while (filterPills.childNodes.length > 0) {
          filterPills.removeChild(filterPills.childNodes[0]);
        }
        STATE_PILLS.forEach(function (spec) {
          var hue = spec[0];
          var label = spec[1];
          var cssHue = spec[2];
          var count = indexMeta.counts[hue] || 0;
          if (hue !== "all" && count === 0 && indexFilter.hue !== hue) {
            return;
          }
          var pill = document.createElement("button");
          pill.setAttribute("type", "button");
          pill.setAttribute("class", "contexts-state-pill" + (indexFilter.hue === hue ? " is-active" : ""));
          if (cssHue !== null) {
            var d = document.createElement("span");
            d.setAttribute("class", "g-dot g-hue-" + cssHue);
            d.setAttribute("aria-hidden", "true");
            pill.appendChild(d);
          }
          pill.appendChild(document.createTextNode(label + " " + count));
          pill.addEventListener("click", function () {
            indexFilter.hue = indexFilter.hue === hue ? "all" : hue;
            refreshIndexFilter();
          });
          filterPills.appendChild(pill);
        });
      }
      if (filterMeta !== null) {
        while (filterMeta.childNodes.length > 0) {
          filterMeta.removeChild(filterMeta.childNodes[0]);
        }
        var span = document.createElement("span");
        span.textContent = res.active ? res.shown + " / " + res.total : res.total + " contexts";
        filterMeta.appendChild(span);
        if (res.active) {
          filterClear = document.createElement("button");
          filterClear.setAttribute("type", "button");
          filterClear.setAttribute("class", "contexts-filter-clear");
          filterClear.textContent = "Clear";
          filterClear.addEventListener("click", function () {
            indexFilter.text = "";
            indexFilter.hue = "all";
            if (filterInput !== null) {
              filterInput.value = "";
            }
            refreshIndexFilter();
          });
          filterMeta.appendChild(filterClear);
        }
      }
    }

    function setSettingsOpen(on) {
      if (!tabbing || settingsPage === null) {
        return;
      }
      settingsOpen = Boolean(on);
      if (settingsOpen) {
        root.setAttribute("hidden", "");
        settingsPage.removeAttribute("hidden");
      } else {
        root.removeAttribute("hidden");
        settingsPage.setAttribute("hidden", "");
      }
      aside(chosen.panel);
      renderSidebar();
      heads();
      if (settingsOpen) {
        document.title = "Settings \u00b7 " + brandName;
      } else if (shown !== null && shown.shown() !== null) {
        var cur = shown.shown();
        document.title = cur.heading || cur.title;
      }
    }

    function openContextsHome() {
      setSettingsOpen(false);
      if (shown !== null) {
        shown.show(0);
      }
    }

    function openWikiTab() {
      setSettingsOpen(false);
      if (shown === null) {
        return;
      }
      var firstWiki = null;
      shown.ordered().forEach(function (t) {
        if (firstWiki === null && t.wiki) {
          firstWiki = t;
        }
      });
      if (firstWiki !== null) {
        shown.show(firstWiki.n);
      } else {
        shown.wiki("Index", true);
      }
    }

    function buildSettingsPage() {
      if (settingsPage === null) {
        return;
      }
      var head = document.createElement("div");
      head.setAttribute("class", "contexts-settings-head");
      var h1 = document.createElement("h1");
      h1.setAttribute("class", "contexts-settings-title");
      h1.textContent = "Settings";
      var sub = document.createElement("span");
      sub.setAttribute("class", "contexts-settings-sub");
      sub.textContent = "display preferences and node view";
      head.appendChild(h1);
      head.appendChild(sub);
      settingsPage.appendChild(head);

      var grid = document.createElement("div");
      grid.setAttribute("class", "contexts-settings-grid");

      var dispCard = document.createElement("section");
      dispCard.setAttribute("class", "contexts-settings-card");
      var dispTitle = document.createElement("h2");
      dispTitle.textContent = "Appearance & Reading";
      dispCard.appendChild(dispTitle);
      function addSettingRow(key, labelText, helpText, choices, value, onChange) {
        var row = document.createElement("label");
        row.setAttribute("class", "contexts-settings-row");
        var desc = document.createElement("span");
        desc.setAttribute("class", "contexts-settings-desc");
        var nameSpan = document.createElement("span");
        nameSpan.textContent = labelText;
        desc.appendChild(nameSpan);
        if (helpText) {
          var helpSpan = document.createElement("span");
          helpSpan.setAttribute("class", "contexts-settings-help");
          helpSpan.textContent = helpText;
          desc.appendChild(helpSpan);
        }
        var sel = document.createElement("select");
        choices.forEach(function (choice) {
          var opt = document.createElement("option");
          opt.value = choice[0];
          opt.textContent = choice[1];
          sel.appendChild(opt);
        });
        sel.value = value;
        sel.addEventListener("change", function () {
          onChange(sel.value);
        });
        registerSelect(key, sel);
        row.appendChild(desc);
        row.appendChild(sel);
        dispCard.appendChild(row);
      }
      addSettingRow("theme", "Theme", "Dark or light glui palette.", THEMES, chosen.theme, applySetting.theme);
      addSettingRow("sidebar", "Sidebar", "Keep the navigation sidebar expanded or collapsed.", SIDEBAR, chosen.sidebar, applySetting.sidebar);
      addSettingRow("runs", "Tool runs", "Fold or expand non-assistant tool runs by default.", RUNS, chosen.runs, applySetting.runs);
      addSettingRow("panel", "Side panel", "Show starred lines and turns beside context logs.", PANEL, chosen.panel, applySetting.panel);
      addSettingRow("text", "Assistant text", "Render Markdown or show plain text.", TEXT, chosen.text, applySetting.text);
      grid.appendChild(dispCard);

      var nodeCard = document.createElement("section");
      nodeCard.setAttribute("class", "contexts-settings-card");
      var nodeTitle = document.createElement("h2");
      nodeTitle.textContent = "Node & Status";
      nodeCard.appendChild(nodeTitle);
      settingsStatus = document.createElement("div");
      settingsStatus.setAttribute("class", "contexts-settings-help");
      settingsStatus.textContent = "Ready.";
      nodeCard.appendChild(settingsStatus);
      var linksRow = document.createElement("div");
      linksRow.setAttribute("class", "contexts-settings-links");
      if (plainUrl !== null) {
        var aPlain = document.createElement("a");
        aPlain.setAttribute("href", plainUrl);
        aPlain.textContent = "Open plain HTML pages";
        linksRow.appendChild(aPlain);
      }
      if (hasWiki) {
        var aWiki = document.createElement("a");
        aWiki.setAttribute("href", html.getAttribute("data-wiki").split("{path}").join("Index"));
        aWiki.textContent = "Open wiki";
        aWiki.addEventListener("click", function (event) {
          if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
            event.preventDefault();
            openWikiTab();
          }
        });
        linksRow.appendChild(aWiki);
      }
      if (linksRow.childNodes.length > 0) {
        nodeCard.appendChild(linksRow);
      }
      grid.appendChild(nodeCard);
      settingsPage.appendChild(grid);
    }

    function renderSidebar() {
      if (!tabbing || sidebarBody === null) {
        return;
      }
      while (sidebarBody.childNodes.length > 0) {
        sidebarBody.removeChild(sidebarBody.childNodes[0]);
      }
      var cur = shown !== null ? shown.shown() : null;
      var makeItem = function (label, countText, active, onClick, opts) {
        opts = opts || {};
        var btn = document.createElement(opts.href ? "a" : "button");
        btn.setAttribute("class", "contexts-sidebar-item" + (active ? " is-active" : ""));
        if (opts.href) {
          btn.setAttribute("href", opts.href);
        } else {
          btn.setAttribute("type", "button");
          btn.addEventListener("click", onClick);
        }
        if (opts.title) {
          btn.setAttribute("title", opts.title);
        }
        var mainSpan = document.createElement("span");
        mainSpan.setAttribute("class", "contexts-sidebar-item-main");
        if (opts.hue) {
          var d = document.createElement("span");
          d.setAttribute("class", "g-dot g-hue-" + opts.hue);
          d.setAttribute("aria-hidden", "true");
          mainSpan.appendChild(d);
        }
        var textSpan = document.createElement("span");
        textSpan.setAttribute("class", "contexts-sidebar-item-text" + (opts.mono ? " contexts-sidebar-mono" : ""));
        textSpan.textContent = label;
        mainSpan.appendChild(textSpan);
        btn.appendChild(mainSpan);
        if (countText !== null && countText !== "") {
          var cSpan = document.createElement("span");
          cSpan.setAttribute("class", "contexts-sidebar-count");
          cSpan.textContent = countText;
          btn.appendChild(cSpan);
        }
        return btn;
      };

      // Section 1: primary views (no section header).
      var navSec = document.createElement("div");
      navSec.setAttribute("class", "contexts-sidebar-section");
      var ctxCount = indexMeta !== null ? String(indexMeta.counts.all) : "";
      navSec.appendChild(makeItem("Contexts", ctxCount, !settingsOpen && cur !== null && cur.n === 0, openContextsHome));
      if (hasWiki) {
        navSec.appendChild(makeItem("Wiki", "", !settingsOpen && cur !== null && cur.wiki, openWikiTab));
      }
      sidebarBody.appendChild(navSec);

      // Section 2: Settings.
      var setSec = document.createElement("div");
      setSec.setAttribute("class", "contexts-sidebar-section");
      setSec.appendChild(makeItem("Settings", "", settingsOpen, function () {
        setSettingsOpen(!settingsOpen);
      }));
      sidebarBody.appendChild(setSec);

      // Section 3: Nodes quick-list (shown when remote nodes are configured).
      if (indexMeta !== null && indexMeta.nodes.length > 0) {
        var nodesSec = document.createElement("div");
        nodesSec.setAttribute("class", "contexts-sidebar-section");
        var upCount = 1 + indexMeta.nodes.filter(function (n) { return n.reached; }).length;
        var nodesLbl = document.createElement("div");
        nodesLbl.setAttribute("class", "contexts-sidebar-label");
        var nl1 = document.createElement("span");
        nl1.textContent = "Nodes";
        var nl2 = document.createElement("span");
        nl2.textContent = upCount + "/" + (1 + indexMeta.nodes.length);
        nodesLbl.appendChild(nl1);
        nodesLbl.appendChild(nl2);
        nodesSec.appendChild(nodesLbl);
        nodesSec.appendChild(makeItem("local", String(indexMeta.localCount), false, openContextsHome, {
          hue: "green",
          mono: true,
          title: "Local node (" + indexMeta.localCount + " contexts)"
        }));
        indexMeta.nodes.forEach(function (node) {
          nodesSec.appendChild(makeItem(node.name, node.reached ? String(node.count) : "off", false, null, {
            href: node.to || null,
            hue: node.reached ? "green" : "red",
            mono: true,
            title: node.title || node.name
          }));
        });
        sidebarBody.appendChild(nodesSec);
      }

      // Section 4: Open tabs.
      var tabsSec = document.createElement("div");
      tabsSec.setAttribute("class", "contexts-sidebar-section");
      var openTabs = shown !== null ? shown.ordered().filter(function (t) { return t.n !== 0; }) : [];
      var tabsLbl = document.createElement("div");
      tabsLbl.setAttribute("class", "contexts-sidebar-label");
      var tl1 = document.createElement("span");
      tl1.textContent = "Open tabs";
      var tl2 = document.createElement("span");
      tl2.textContent = String(openTabs.length);
      tabsLbl.appendChild(tl1);
      tabsLbl.appendChild(tl2);
      tabsSec.appendChild(tabsLbl);
      if (openTabs.length === 0) {
        var none = document.createElement("div");
        none.setAttribute("class", "contexts-sidebar-empty");
        none.textContent = "None open";
        tabsSec.appendChild(none);
      } else {
        openTabs.forEach(function (t) {
          var row = document.createElement("div");
          row.setAttribute("class", "contexts-sidebar-tab-row");
          var isCur = !settingsOpen && cur !== null && cur.n === t.n;
          var item = makeItem(t.title, "", isCur, function () {
            setSettingsOpen(false);
            shown.show(t.n);
          }, { title: t.heading || t.title });
          var x = document.createElement("button");
          x.setAttribute("type", "button");
          x.setAttribute("class", "contexts-sidebar-tab-close");
          x.setAttribute("title", "Close " + t.title);
          x.setAttribute("aria-label", "Close " + t.title);
          x.textContent = "\u00d7";
          x.addEventListener("click", function () {
            shown.close(t.n);
          });
          row.appendChild(item);
          row.appendChild(x);
          tabsSec.appendChild(row);
        });
      }
      sidebarBody.appendChild(tabsSec);
    }

    if (tabbing) {
      buildSettingsPage();
    }
    if (log) {
      edged(html, chosen.width, function (px) {
        save("width", px);
      });
      // The log's start and end, a click away, at the bottom right.
      var ends = document.createElement("div");
      ends.setAttribute("class", "contexts-ends");
      [
        ["\u2912", "the log's start", function () {
          var view = logShown();
          if (view !== null) {
            view.send(["Start"]);
          }
        }],
        ["\u2913", "the log's end", function () {
          if (page) {
            page.scrollTop = page.scrollHeight;
          }
        }]
      ].forEach(function (end) {
        var b = document.createElement("button");
        b.setAttribute("type", "button");
        b.setAttribute("title", end[1]);
        b.setAttribute("aria-label", end[1]);
        b.textContent = end[0];
        b.addEventListener("click", end[2]);
        ends.appendChild(b);
      });
      document.body.appendChild(ends);
    }
    // Always use the Native look; the Log look is deprecated and hidden.
    html.classList.add("g-native");
    html.classList.remove("g-log");
    if (tabbing) {
      html.classList.toggle("contexts-sidebar-collapsed", chosen.sidebar === "collapsed");
    }
    theme(chosen.theme);
    aside(chosen.panel);
    renderSidebar();
    var page = document.scrollingElement;
    var every = function (tick) {
      var showing = function () {
        if (document.visibilityState !== "hidden") {
          tick();
        }
      };
      window.setInterval(showing, EVERY_MS);
      document.addEventListener("visibilitychange", showing);
    };
    // The strip's program, and the wiki's, if the node has a wiki, each
    // fetched; then done(why, strip, wiki): why the strip's couldn't come,
    // or null; and the wiki's, or null if it couldn't come, as the page then
    // says.
    var programs = function (done) {
      var strip = null;
      var wiki = null;
      var why = null;
      var left = 2;
      var one = function () {
        left--;
        if (left === 0) {
          done(why, strip, wiki);
        }
      };
      get(new URL("compiled/tabs.json", here).href, function (lost, value) {
        why = lost;
        strip = value;
        one();
      });
      if (html.getAttribute("data-wiki") === null) {
        one();
        return;
      }
      get(new URL("compiled/wiki.json", here).href, function (lost, value) {
        if (lost !== null) {
          status("couldn't load the wiki's program: " + lost, true);
        }
        wiki = lost === null ? value : null;
        one();
      });
    };
    get(new URL("compiled/contexts.json", here).href, function (why, program) {
      if (why !== null) {
        status("couldn't load the program: " + why, true);
        return;
      }
      if (tabbing) {
        programs(function (why, strip, wiki) {
          if (why !== null) {
            status("couldn't load the tabs' program: " + why, true);
            return;
          }
          var open = html.getAttribute("data-open");
          shown = tabs({
            holder: root,
            strip: stripRoot,
            program: program,
            strip_program: strip,
            wiki_program: wiki,
            index: html.getAttribute("data-index"),
            tab: html.getAttribute("data-tab"),
            log: html.getAttribute("data-log"),
            home: html.getAttribute("data-home"),
            wiki: html.getAttribute("data-wiki"),
            wfacts: html.getAttribute("data-wfacts"),
            wfound: html.getAttribute("data-wfound"),
            wdiff: html.getAttribute("data-wdiff"),
            open: open !== null && OPENS.test(open) ? Number(open) : null,
            jump: open !== null && OPENS.test(open) ? markOf(window.location.hash) : null,
            wopen: html.getAttribute("data-wopen"),
            kept: {
              tabs: open_,
              tab: chosen.tab,
              places: places,
              wiki: wikiKept || {}
            },
            keep_tabs: function (words, word) {
              words = words.slice();
              while (words.join("-").length > 64) {
                words.shift();
              }
              chosen.tabs = words.join("-");
              remember("tabs", chosen.tabs);
              Object.keys(chosen).forEach(function (name) {
                if (/^at-/.test(name) && words.indexOf(name.slice(3)) < 0) {
                  delete chosen[name];
                }
              });
              save("tab", word);
            },
            keep_wiki: keepWikiTabs,
            at: function (tab) {
              if (!page || tab.view === null) {
                return null;
              }
              if (page.scrollTop + page.clientHeight >= page.scrollHeight - 8) {
                return "end";
              }
              // Below the strip, and the log's title, which stays under it.
              var title = tab.root.querySelector(".g-window > .g-row");
              var below = Math.max(top.getBoundingClientRect().bottom, title !== null ? title.getBoundingClientRect().bottom : 0);
              return placeOf(tab.view, tab.root.querySelectorAll(".g-box > .g-entry"), function (row) {
                return row.getBoundingClientRect().bottom > below;
              });
            },
            keep_place: function (n, at) {
              var name = "at-" + n;
              if (at === null) {
                if (Object.prototype.hasOwnProperty.call(chosen, name)) {
                  delete chosen[name];
                  keep();
                }
                return;
              }
              var others = Object.keys(chosen).filter(function (one) {
                return /^at-/.test(one) && one !== name;
              });
              if (others.length >= PLACES) {
                delete chosen[others[0]];
              }
              chosen[name] = String(at);
              keep();
            },
            get: get,
            post: keepIn,
            status: status,
            settings: function () {
              return {
                opening: chosen.runs === "open",
                aside: chosen.panel === "shown",
                formatting: chosen.text === "markdown",
                sections: sections()
              };
            },
            keep_sections: keepSections,
            title: function (text) {
              document.title = text;
              heads();
            },
            address: function (url, state) {
              window.history.replaceState(state, "", url);
            },
            push: function (url, state) {
              window.history.pushState(state, "", url);
            },
            showing: function () {
              if (settingsOpen) {
                setSettingsOpen(false);
              }
              aside(chosen.panel);
              heads();
              renderSidebar();
            },
            on_tabs: function () {
              renderSidebar();
            },
            on_index: function (steps, tab0, view0) {
              indexMeta = summarizeIndex(steps);
              indexView = view0;
              indexRoot = tab0.root;
              refreshIndexFilter();
              renderSidebar();
            },
            top: function () {
              return page ? page.scrollTop : 0;
            },
            go: function (top) {
              if (page) {
                page.scrollTop = top;
              }
            },
            end: function () {
              if (page) {
                page.scrollTop = page.scrollHeight;
              }
            },
            keep: keepRows
          });
          aside(chosen.panel);
          every(shown.tick);
          // The browser's Back and Forward, through the tabs shown and a wiki
          // tab's pages, which the page scrolls to itself.
          if ("scrollRestoration" in window.history) {
            window.history.scrollRestoration = "manual";
          }
          window.addEventListener("popstate", function (event) {
            shown.popped(event.state);
          });
          var settling = null;
          window.addEventListener(
            "scroll",
            function () {
              if (settling !== null) {
                window.clearTimeout(settling);
              }
              settling = window.setTimeout(function () {
                settling = null;
                shown.settle();
              }, SETTLE_MS);
            },
            { passive: true }
          );
        });
        return;
      }
      shown = start({
        root: root,
        program: program,
        opening: log ? chosen.runs === "open" : undefined,
        aside: log ? chosen.panel === "shown" : undefined,
        formatting: log ? chosen.text === "markdown" : undefined,
        sections: log ? sections() : undefined,
        keep_sections: keepSections,
        grow: html.getAttribute("data-grow"),
        stars: html.getAttribute("data-stars"),
        pins: html.getAttribute("data-pins"),
        post: keepIn,
        every: every,
        facts: html.getAttribute("data-facts"),
        before: html.getAttribute("data-before"),
        after: html.getAttribute("data-after"),
        around: html.getAttribute("data-around"),
        run: html.getAttribute("data-run"),
        body: html.getAttribute("data-body"),
        get: get,
        status: status,
        on_facts: log ? null : function (steps, view0) {
          indexMeta = summarizeIndex(steps);
          indexView = view0;
          indexRoot = root;
          refreshIndexFilter();
        },
        keep: function (update) {
          keepRows(document, update);
        },
        shown: function () {
          heads();
          if (page && html.getAttribute("data-before") !== null) {
            page.scrollTop = page.scrollHeight;
          }
        }
      });
    });
  }

  if (here !== null && document.documentElement.getAttribute("data-facts") !== null) {
    if (document.body) {
      boot();
    } else {
      document.addEventListener("DOMContentLoaded", boot);
    }
  }

  return { start: start, tabs: tabs, placeOf: placeOf, summarizeIndex: summarizeIndex, applyIndexFilter: applyIndexFilter, THEMES: THEMES, RUNS: RUNS, PANEL: PANEL, SECTION: SECTION, TEXT: TEXT, SIDEBAR: SIDEBAR };
})();
