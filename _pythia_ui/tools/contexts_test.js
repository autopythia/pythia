// tools/contexts_test.js: runs the tests of web/contexts.js, the host's
// part of pythia's contexts in a browser, and reports them in TAP
// (tools/tap.js). It starts the program, lem/contexts.lem, compiled, which
// src/glui/tests.rs writes as CONTEXTS_TESTS to target/web/
// contexts_tests.js, in a stand-in DOM (tools/stand_in_dom.js), with a
// `get` that holds each request until a case answers it: the page's
// facts; the rows before a line, which it asks for when the program sends
// LoadBefore; a run's items, when it sends LoadRun; items' bodies, when
// it sends Load; each once while it comes, and again after it failed; and
// the panel's pins, once a star is kept. A page of the wiki's runs the
// wiki's program, lem/wiki.lem, also in CONTEXTS_TESTS, which asks for
// what a search found, when it sends Search, and a change's diff, when it
// sends LoadDiff; in a page of tabs, in a tab of its own, which goes from
// page to page as its links say. `make js-test` runs lem.js, glem.js,
// glui.js, contexts.js, the program, tools/tap.js, tools/stand_in_dom.js
// and this as one script.

(function () {
  "use strict";

  // A page that starts, as contexts.start would in a browser, and what it
  // asks for and says; a log's, unless `more` says otherwise, as with
  // {opening: true}, or {grow: null} for the index. it.tick() is what the
  // browser calls every few seconds.
  function page(more) {
    var doc = new standInDom.Document();
    var it = { asked: [], waiting: new Map(), said: [], kept: 0, shown: 0, tick: null };
    var o = {
      root: doc.createElement("div"),
      program: CONTEXTS_TESTS.program,
      grow: "/f/grow/{lines}",
      every: function (tick) {
        it.tick = tick;
      },
      facts: "/f/page",
      before: "/f/before/{line}",
      after: "/f/after/{line}",
      around: "/f/around/{line}",
      run: "/f/run/{run}",
      body: "/f/body/{line}",
      keep: function (update) {
        it.kept++;
        update();
      },
      shown: function () {
        it.shown++;
      },
      get: function (url, done) {
        it.asked.push(url);
        it.waiting.set(url, done);
      },
      status: function (text, wrong) {
        it.said.push((wrong ? "wrong: " : "") + text.replace(/in \d+ ms/, "in N ms"));
      }
    };
    Object.keys(more || {}).forEach(function (name) {
      o[name] = more[name];
    });
    it.view = contexts.start(o);
    return it;
  }

  // Answers a request that the page made, with a value or why it failed.
  function answer(it, url, why, value) {
    var done = it.waiting.get(url);
    if (done === undefined) {
      throw new Error("the page didn't ask for " + url);
    }
    it.waiting.delete(url);
    done(why, value);
  }

  // A relation's facts, as lem writes them, a line each.
  function facts(it, name) {
    var prog = it.view.runtime.prog.lem;
    var r = prog.rel(name);
    return it.view.runtime.lem.relFacts(r).map(function (fact) {
      return prog.factText(r, fact.tuple);
    });
  }

  function opened(it, line, open) {
    it.view.send(["Toggled", ["Ent", line], open]);
  }

  function ran(it, line, open) {
    it.view.send(["Toggled", ["RunBox", line], open]);
  }

  // A log of six lines: the start's run, then turn 1's message, run and
  // message, of which the last three rows come with the page.
  var LOG = [
    ["+", "Page", { title: "ui-0", items: "/f/item/", turns: "/f/turn-page/", first: 1 }],
    ["+", "Length", { lines: 6 }],
    ["+", "Turn", { n: 0, label: "The start \u00b7 2 items", title: "", line: 1 }],
    ["+", "Turn", { n: 1, label: "Turn 1 \u00b7 4 items", title: "Plan the GUI", line: 3 }],
    ["+", "Chunk", { first: 3, last: 6 }],
    ["+", "Message", { line: 3, turn: 1, tone: "User", label: "[user]", text: "Plan the GUI" }],
    ["+", "Run", { line: 4, turn: 1, last: 5, text: "2 tool calls: exec_command 2" }],
    ["+", "Message", { line: 6, turn: 1, tone: "Assistant", label: "[assistant]", text: "Done." }]
  ];

  var EARLIER = [
    ["+", "Chunk", { first: 1, last: 2 }],
    ["+", "Run", { line: 1, turn: 0, last: 2, text: "2 other" }]
  ];

  // What the log gains, three lines, turn 2's; and the rows that they make:
  // its message, then a run, as the page asks for them after line 6.
  var GROWN = [
    ["-", "Length", { lines: 6 }],
    ["+", "Length", { lines: 9 }],
    ["+", "Turn", { n: 2, label: "Turn 2 \u00b7 3 items", title: "Go on", line: 7 }]
  ];
  var LATER = [
    ["+", "Chunk", { first: 7, last: 9 }],
    ["+", "Message", { line: 7, turn: 2, tone: "User", label: "[user]", text: "Go on" }],
    ["+", "Run", { line: 8, turn: 2, last: 9, text: "2 tool calls: exec_command 2" }]
  ];

  // A page whose `keep` notes, after each update, whether the marker of
  // later rows shows at the end of the rows: what a browser would show,
  // since it shows nothing within the task that runs it.
  function marked(more) {
    var it = page(Object.assign({}, more, {
      keep: function (update) {
        it.kept++;
        update();
        it.marks.push(facts(it, "Near").some(function (fact) {
          return fact.indexOf("Near(After,") === 0;
        }) ? "the marker of later rows shows" : "no marker of later rows");
      }
    }));
    it.marks = [];
    return it;
  }

  // The panel's pins: the user's message, and the answer, line 6.
  var PIN3 = ["+", "Pin", { line: 3, turn: 1, tone: "User", label: "[user]", gist: "Plan the GUI" }];
  var PIN6 = ["+", "Pin", { line: 6, turn: 1, tone: "Assistant", label: "[assistant]", gist: "Done." }];

  // A page of the wiki's, with a change in its history.
  var WIKI = [
    ["+", "Page", { title: "Index", name: "Index", text: "# Home", links: "" }],
    ["+", "Rev", { n: 0, id: "none-aaaa", label: "21:40 write", text: "by feat-1 (12)" }]
  ];

  // The same page, in its tab: with a link to the line of the call that
  // changed it, in context 7's log, and one to another page, which links to
  // it.
  var WIKI_TAB = [
    ["+", "Page", { title: "Index \u00b7 wiki", name: "Index", text: "# Home", links: "" }],
    ["+", "Changed", { text: "changed 21:40 by ctx (7)", call: "its call, line 5 of ctx (7)", to: "/f/c/7#L5" }],
    ["+", "Back", { n: 0, name: "Notes/Plan", to: "/f/w/Notes/Plan" }]
  ];
  var PLAN = [["+", "Page", { title: "Notes/Plan \u00b7 wiki", name: "Notes/Plan", text: "# Plan", links: "" }]];

  // A tab's page and its history, as it says them.
  function where(tab) {
    return tab.n + " at " + tab.page + ", back " + tab.back.join(",") + ", forward " + tab.forward.join(",");
  }

  var RUN = [
    ["+", "RunLoaded", { run: 4 }],
    ["+", "Item", { line: 4, run: 4, tone: "Tool", label: "[tool-call] exec_command", gist: "ls", body: true }],
    ["+", "Item", { line: 5, run: 4, tone: "Tool", label: "[tool-ret] exec_command", gist: "2 lines", body: true }]
  ];

  // A page with its log, and run 4 open, with its items.
  function shown() {
    var it = page();
    answer(it, "/f/page", null, LOG);
    ran(it, 4, true);
    answer(it, "/f/run/4", null, RUN);
    return it;
  }

  function body(line, text) {
    return [["+", "Body", { line: line, part: 0, text: text, diff: false }]];
  }

  // A page of tabs, as contexts.tabs shows one in a browser, and what it
  // asks for, says and keeps: the index's tab first, and those that `more`
  // says, as {kept: {tabs, tab, places, wiki}}, {open: n} or {wopen: page};
  // with the wiki's program, so that a page of the wiki's shows in a tab of
  // its own. Where the tab shown is, as a browser would say, is it.at; the
  // state that each address keeps, it.states; the moves that the browser's
  // history keeps, it.pushed; and what the wiki's tabs keep, it.wikis.
  function tabbed(more) {
    var doc = new standInDom.Document();
    var it = { doc: doc, asked: [], waiting: new Map(), said: [], kept: [], titles: [], addresses: [], states: [], pushed: [], wikis: [], top: 0, ends: 0, at: null, places: [] };
    var o = {
      holder: doc.createElement("div"),
      strip: doc.createElement("div"),
      program: CONTEXTS_TESTS.program,
      strip_program: CONTEXTS_TESTS.tabs,
      index: "/f/index",
      tab: "/f/tab/{id}",
      log: "/f/c/{id}",
      home: "/f/",
      wiki_program: CONTEXTS_TESTS.wiki,
      wiki: "/f/w/{path}",
      wfacts: "/f/wfacts/{path}",
      wfound: "/f/wfound/{text}",
      wdiff: "/f/wdiff/{id}",
      get: function (url, done) {
        it.asked.push(url);
        it.waiting.set(url, done);
      },
      post: function (url, value, done) {
        done(null);
      },
      status: function (text, wrong) {
        it.said.push((wrong ? "wrong: " : "") + text.replace(/in \d+ ms/, "in N ms"));
      },
      settings: function () {
        return { opening: false, aside: false };
      },
      kept: { tabs: [], tab: 0 },
      open: null,
      keep_tabs: function (words, shown) {
        it.kept.push(words.join("-") + " shows " + shown);
      },
      keep_wiki: function (kept) {
        it.wikis.push(JSON.stringify(kept));
      },
      at: function () {
        return it.at;
      },
      keep_place: function (n, at) {
        it.places.push(n + " at " + at);
      },
      title: function (text) {
        it.titles.push(text);
      },
      address: function (url, state) {
        it.addresses.push(url);
        it.states.push(JSON.stringify(state));
      },
      push: function (url, state) {
        it.pushed.push(url + " " + JSON.stringify(state));
      },
      showing: function () {},
      top: function () {
        return it.top;
      },
      go: function (top) {
        it.top = top;
      },
      end: function () {
        it.ends++;
      },
      keep: function (root, update) {
        update();
      }
    };
    Object.keys(more || {}).forEach(function (name) {
      o[name] = more[name];
    });
    it.holder = o.holder;
    it.tabs = contexts.tabs(o);
    return it;
  }

  // What a context's tab names, for tab `n`.
  function tabOf(n) {
    return {
      id: String(n), title: "ctx (" + n + ")", facts: "/f/page/" + n, before: "/f/before/{line}",
      after: "/f/after/{line}", around: "/f/around/{line}", run: "/f/run/{run}", body: "/f/body/{line}",
      grow: "/f/grow/" + n + "/{lines}", stars: null, pins: null, plain: "/p/" + n
    };
  }

  // The strip's facts of a relation, as lem writes them.
  function strip(it, name) {
    var runtime = it.tabs.strip.runtime;
    var prog = runtime.prog.lem;
    var r = prog.rel(name);
    return runtime.lem.relFacts(r).map(function (fact) {
      return prog.factText(r, fact.tuple);
    });
  }

  // The first link in `e` to `href`, or null.
  function linkTo(e, href) {
    if (e.nodeType === 1 && e.localName === "a" && e.getAttribute("href") === href) {
      return e;
    }
    for (var i = 0; i < e.childNodes.length; i++) {
      var found = linkTo(e.childNodes[i], href);
      if (found !== null) {
        return found;
      }
    }
    return null;
  }

  // A log's rows, in the view in `root`: the entries of its first box.
  function rowsOf(root) {
    var box = null;
    var find = function (e) {
      if (box === null && e.nodeType === 1) {
        if ((" " + e.getAttribute("class") + " ").indexOf(" g-box ") >= 0) {
          box = e;
          return;
        }
        e.childNodes.forEach(find);
      }
    };
    find(root);
    return box === null ? [] : box.childNodes.filter(function (e) {
      return (" " + e.getAttribute("class") + " ").indexOf(" g-entry ") >= 0;
    });
  }

  // How many times the page said something went wrong.
  function wrong(it) {
    return it.said.filter(function (text) {
      return text.indexOf("wrong: ") === 0;
    }).length;
  }

  // Which of the holder's tabs show, by order.
  function showing(it) {
    var shown = [];
    it.holder.childNodes.forEach(function (root, at) {
      if (root.getAttribute("hidden") === null) {
        shown.push(at);
      }
    });
    return shown.join(" ");
  }

  var INDEX = [
    ["+", "Page", { title: "Contexts" }],
    ["+", "Context", { id: "c7", title: "Seven", model: "m", turns: 2, lines: 30, size: "3 KB", changed: "now", rank: 0, to: "/f/c/7" }]
  ];

  var cases = [
    [
      "the page asks for its facts, shows its last rows, and says it's shown",
      function () {
        var it = page();
        answer(it, "/f/page", null, LOG);
        return it.asked.concat(it.said, facts(it, "Entry").length + " entries", "shown " + it.shown);
      },
      ["/f/page", "8 facts, shown in N ms", "4 entries", "shown 1"]
    ],
    [
      "the earlier rows: asked for once while they come, and shown in place",
      function () {
        var it = page();
        answer(it, "/f/page", null, LOG);
        it.view.send(["Earlier", 3]);
        it.view.send(["Earlier", 3]);
        var asked = it.asked.slice();
        answer(it, "/f/before/3", null, EARLIER);
        return asked.concat(facts(it, "Entry").length + " entries", "kept " + it.kept, facts(it, "Near").length + " near");
      },
      ["/f/page", "/f/before/3", "6 entries", "kept 1", "0 near"]
    ],
    [
      "earlier rows that can't come: the end says why, and asks no more",
      function () {
        var it = page();
        answer(it, "/f/page", null, LOG);
        var near = facts(it, "Near");
        it.view.send(["Earlier", 3]);
        answer(it, "/f/before/3", "502 Bad Gateway", null);
        return near.concat(facts(it, "EarlierFailed"), facts(it, "Near").length + " near");
      },
      ["Near(Before, Earlier(3))", 'EarlierFailed(3, "502 Bad Gateway")', "0 near"]
    ],
    [
      "opening a run asks for its items, once while they come",
      function () {
        var it = page();
        answer(it, "/f/page", null, LOG);
        ran(it, 4, true);
        ran(it, 4, false);
        ran(it, 4, true);
        var asked = it.asked.slice();
        answer(it, "/f/run/4", null, RUN);
        return asked.concat(facts(it, "Entry").length + " entries", facts(it, "Opened"), facts(it, "RunLoaded"));
      },
      ["/f/page", "/f/run/4", "6 entries", "Opened(4)", "RunLoaded(4)"]
    ],
    [
      "a run whose items can't come: it says why; opened again, they come",
      function () {
        var it = page();
        answer(it, "/f/page", null, LOG);
        ran(it, 4, true);
        answer(it, "/f/run/4", "502 Bad Gateway", null);
        var first = facts(it, "RunFailed");
        ran(it, 4, false);
        ran(it, 4, true);
        var meanwhile = facts(it, "RunFailed").length + " failed while they come";
        answer(it, "/f/run/4", null, RUN);
        return first.concat(meanwhile, facts(it, "RunFailed"), facts(it, "RunLoaded"), it.asked);
      },
      ['RunFailed(4, "502 Bad Gateway")', "0 failed while they come", "RunLoaded(4)", "/f/page", "/f/run/4", "/f/run/4"]
    ],
    [
      "a run's items that aren't a list of steps",
      function () {
        var it = page();
        answer(it, "/f/page", null, LOG);
        ran(it, 4, true);
        answer(it, "/f/run/4", null, { line: 4 });
        return facts(it, "RunFailed");
      },
      ["RunFailed(4, \"its items aren't a list of steps\")"]
    ],
    [
      "opening an entry asks for its body, once while it comes",
      function () {
        var it = shown();
        opened(it, 4, true);
        opened(it, 4, false);
        opened(it, 4, true);
        var asked = it.asked.slice();
        answer(it, "/f/body/4", null, body(4, "a\nb"));
        return asked.concat(facts(it, "Code").length + " code", facts(it, "Asked"));
      },
      ["/f/page", "/f/run/4", "/f/body/4", "3 code", "Asked(4)"]
    ],
    [
      "a body that can't come: the entry says why; opened again, it comes",
      function () {
        var it = shown();
        opened(it, 4, true);
        answer(it, "/f/body/4", "404 Not Found", null);
        var first = facts(it, "Failed");
        opened(it, 4, false);
        opened(it, 4, true);
        var meanwhile = facts(it, "Failed").length + " failed while it comes";
        answer(it, "/f/body/4", null, body(4, "ok"));
        return first.concat(meanwhile, facts(it, "Failed"), facts(it, "Body"), it.asked);
      },
      [
        'Failed(4, "404 Not Found")',
        "0 failed while it comes",
        'Body(4, 0, "ok", False)',
        "/f/page",
        "/f/run/4",
        "/f/body/4",
        "/f/body/4"
      ]
    ],
    [
      "a body that isn't a list of steps",
      function () {
        var it = shown();
        opened(it, 5, true);
        answer(it, "/f/body/5", null, { text: "a" });
        return facts(it, "Failed");
      },
      ["Failed(5, \"its body isn't a list of steps\")"]
    ],
    [
      "expanding a truncated body fetches /full, handles failure, and replaces in place",
      function () {
        var it = shown();
        opened(it, 4, true);
        answer(it, "/f/body/4", null, body(4, "short\n\u2026").concat([
          ["+", "Truncated", { line: 4, label: "Show all (+50 characters)" }]
        ]));
        it.view.send(["ShowFull", 4]);
        answer(it, "/f/body/4/full", "500 Error", null);
        var err = facts(it, "FullFailed");
        it.view.send(["ShowFull", 4]);
        answer(it, "/f/body/4/full", null, body(4, "full text").concat([
          ["+", "FullLoaded", { line: 4 }]
        ]));
        return err.concat(facts(it, "FullFailed"), facts(it, "Body"), facts(it, "FullLoaded"), it.asked);
      },
      [
        'FullFailed(4, "500 Error")',
        'Body(4, 0, "full text", False)',
        "FullLoaded(4)",
        "/f/page",
        "/f/run/4",
        "/f/body/4",
        "/f/body/4/full",
        "/f/body/4/full"
      ]
    ],
    [
      "a body with facts that the program refuses: the page and the entry say so",
      function () {
        var it = shown();
        opened(it, 5, true);
        answer(it, "/f/body/5", null, [["+", "Body", { line: 5, part: "one", text: "a", diff: false }]]);
        return it.said.slice(1).concat(facts(it, "Body").length + " parts", facts(it, "Failed"));
      },
      [
        "wrong: error: Body's `part` is an Int, not a string",
        "0 parts",
        'Failed(5, "Body\'s `part` is an Int, not a string")'
      ]
    ],
    [
      "every run open from the start: it asks for its items near the screen, once while they come",
      function () {
        var it = page({ opening: true });
        answer(it, "/f/page", null, LOG);
        var asked = it.asked.slice();
        var near = facts(it, "Near");
        it.view.send(["Fill", 4]);
        it.view.send(["Fill", 4]);
        asked = asked.concat(it.asked.slice(asked.length));
        answer(it, "/f/run/4", null, RUN);
        var runs = facts(it, "Entry").filter(function (fact) {
          return fact.indexOf("Entry(RunBox(") === 0;
        });
        return asked.concat(near, runs, facts(it, "Near").length + " near");
      },
      [
        "/f/page",
        "/f/run/4",
        "Near(Before, Earlier(3))",
        "Near(RunBox(4), Fill(4))",
        'Entry(RunBox(4), "2 tool calls: exec_command 2", "", "4", Dim, True, "/f/item/4", True, False, False, Log, 8)',
        "1 near"
      ]
    ],
    [
      "a log that grows: the page asks what it gained, one request at a time; with the log's end, it asks for the new rows too, and shows both in one task, with no marker of later rows between",
      function () {
        var it = marked();
        it.tick();
        var before = it.asked.length;
        answer(it, "/f/page", null, LOG);
        it.tick();
        it.tick();
        answer(it, "/f/grow/6", null, GROWN);
        var meanwhile = facts(it, "Length").concat(facts(it, "Turn").length + " turns");
        it.tick();
        answer(it, "/f/after/6", null, LATER);
        var shown = facts(it, "Last").concat(facts(it, "Length"), facts(it, "Turn").length + " turns", facts(it, "Near"));
        it.tick();
        answer(it, "/f/grow/9", null, []);
        return [before + " asked before its facts"].concat(meanwhile, it.asked, it.kept + " kept", it.marks, shown);
      },
      [
        "1 asked before its facts",
        "Length(6)",
        "2 turns",
        "/f/page",
        "/f/grow/6",
        "/f/after/6",
        "/f/grow/9",
        "1 kept",
        "no marker of later rows",
        "Last(9)",
        "Length(9)",
        "3 turns",
        "Near(Before, Earlier(3))"
      ]
    ],
    [
      "a log whose last run grows, as tool calls come: its row, the same element, says so, with no marker of later rows between",
      function () {
        var it = marked();
        answer(it, "/f/page", null, LOG.concat([["-", "Length", { lines: 6 }], ["+", "Length", { lines: 9 }]], GROWN.slice(2), LATER));
        var run = function () {
          return facts(it, "Entry").filter(function (fact) {
            return fact.indexOf("Entry(RunBox(8),") === 0;
          });
        };
        var row = function () {
          var found = null;
          it.view.widgets.forEach(function (w) {
            if (w.key === "RunBox(8)") {
              found = w.made.element;
            }
          });
          return found;
        };
        var was = run();
        var element = row();
        it.tick();
        answer(it, "/f/grow/9", null, [
          ["-", "Length", { lines: 9 }],
          ["+", "Length", { lines: 10 }],
          ["+", "Turn", { n: 2, label: "Turn 2 \u00b7 4 items", title: "Go on", line: 7 }]
        ]);
        answer(it, "/f/after/9", null, [
          ["+", "Chunk", { first: 8, last: 10 }],
          ["+", "Run", { line: 8, turn: 2, last: 10, text: "3 tool calls: exec_command 3" }],
          ["+", "Item", { line: 10, run: 8, tone: "Tool", label: "[tool-call] exec_command", gist: "ls", body: true }]
        ]);
        var same = element !== null && row() === element ? "the run's row is the same element" : "the run's row is a new element";
        return was.concat(run(), it.asked, it.kept + " kept", it.marks, same, facts(it, "Last"));
      },
      [
        'Entry(RunBox(8), "2 tool calls: exec_command 2", "", "8", Dim, True, "/f/item/8", False, False, False, Log, 16)',
        'Entry(RunBox(8), "3 tool calls: exec_command 3", "", "8", Dim, True, "/f/item/8", False, False, False, Log, 16)',
        "/f/page",
        "/f/grow/9",
        "/f/after/9",
        "1 kept",
        "no marker of later rows",
        "the run's row is the same element",
        "Last(10)"
      ]
    ],
    [
      "a log that grows while its page hasn't its end: what it gained shows alone, and the marker of later rows asks for them near the screen, as before",
      function () {
        var it = marked();
        answer(it, "/f/page", null, LOG.concat([["-", "Length", { lines: 6 }], ["+", "Length", { lines: 7 }]]));
        it.tick();
        answer(it, "/f/grow/7", null, [["-", "Length", { lines: 7 }], ["+", "Length", { lines: 9 }]]);
        return it.asked.concat(it.marks, facts(it, "Near"), facts(it, "Length"));
      },
      [
        "/f/page",
        "/f/grow/7",
        "the marker of later rows shows",
        "Near(After, Later(6))",
        "Near(Before, Earlier(3))",
        "Length(9)"
      ]
    ],
    [
      "a log's new rows that can't come with what it gained: it shows alone, without a word, and the marker of later rows asks for them near the screen, as before",
      function () {
        var it = marked();
        answer(it, "/f/page", null, LOG);
        it.tick();
        answer(it, "/f/grow/6", null, GROWN);
        answer(it, "/f/after/6", "502 Bad Gateway", null);
        it.tick();
        return it.asked.concat(it.marks, facts(it, "Near"), facts(it, "Length"), it.said.slice(1));
      },
      [
        "/f/page",
        "/f/grow/6",
        "/f/after/6",
        "/f/grow/9",
        "the marker of later rows shows",
        "Near(After, Later(6))",
        "Near(Before, Earlier(3))",
        "Length(9)"
      ]
    ],
    [
      "a log's new rows that the program refuses: what it gained shows, the end of the rows says why, as when the program asks for them, and the page goes on asking what changed",
      function () {
        var it = marked();
        answer(it, "/f/page", null, LOG);
        it.tick();
        answer(it, "/f/grow/6", null, GROWN);
        answer(it, "/f/after/6", null, [["+", "Chunk", { first: 7, last: "nine" }]]);
        it.tick();
        return it.asked.concat(facts(it, "LaterFailed"), facts(it, "Length"), it.said.slice(1));
      },
      [
        "/f/page",
        "/f/grow/6",
        "/f/after/6",
        "/f/grow/9",
        'LaterFailed(6, "Chunk\'s `last` is an Int, not a string")',
        "Length(9)",
        "wrong: error: Chunk's `last` is an Int, not a string"
      ]
    ],
    [
      "a log's dot follows what its context is doing, as the page asks what it gained, with lines or without",
      function () {
        var it = page();
        answer(it, "/f/page", null, LOG.concat([
          ["-", "Page", LOG[0][2]],
          ["+", "Page", { title: "ui-0", items: "/f/item/", turns: "/f/turn-page/", first: 1, id: "ui-0" }],
          ["+", "Activity", { id: "ui-0", hue: "Green", why: "Running: sampling." }]
        ]));
        var seen = facts(it, "Dot");
        it.tick();
        answer(it, "/f/grow/6", null, [["+", "Activity", { id: "ui-0", hue: "Green", why: "Running: sampling." }]]);
        seen = seen.concat(facts(it, "Dot"));
        it.tick();
        answer(it, "/f/grow/6", null, [["+", "Activity", { id: "ui-0", hue: "Yellow", why: "Waiting: the CLI waits for input." }]]);
        return seen.concat(facts(it, "Dot"), facts(it, "Activity").length + " activity", it.asked);
      },
      [
        'Dot(TitleDot, Green, "Running: sampling.", TitleRow, 0)',
        'Dot(TitleDot, Green, "Running: sampling.", TitleRow, 0)',
        'Dot(TitleDot, Yellow, "Waiting: the CLI waits for input.", TitleRow, 0)',
        "1 activity",
        "/f/page",
        "/f/grow/6",
        "/f/grow/6"
      ]
    ],
    [
      "what a log gained can't come, or the program refuses it: the page says why, and asks no more",
      function () {
        var it = page();
        answer(it, "/f/page", null, LOG);
        it.tick();
        answer(it, "/f/grow/6", "409 Conflict", null);
        it.tick();
        var other = page();
        answer(other, "/f/page", null, LOG);
        other.tick();
        answer(other, "/f/grow/6", null, [["+", "Length", { lines: "many" }]]);
        other.tick();
        return it.asked.concat(it.said.slice(1), other.asked, other.said.slice(1));
      },
      [
        "/f/page",
        "/f/grow/6",
        "wrong: live updates stopped: 409 Conflict",
        "/f/page",
        "/f/grow/6",
        "wrong: error: Length's `lines` is an Int, not a string",
        "wrong: live updates stopped: Length's `lines` is an Int, not a string"
      ]
    ],
    [
      "an index that follows its contexts: what changed, and what went",
      function () {
        var it = page({ grow: null });
        var index = [
          ["+", "Page", { title: "Contexts" }],
          ["+", "Context", { id: "a", title: "One", model: "m", turns: 1, lines: 10, size: "1 KB", changed: "now", rank: 0, to: "/a" }],
          ["+", "Context", { id: "b", title: "Two", model: "m", turns: 2, lines: 20, size: "2 KB", changed: "1 min ago", rank: 1, to: "/b" }]
        ];
        it.tick();
        answer(it, "/f/page", null, index);
        it.tick();
        var later = [
          index[0],
          ["+", "Context", { id: "a", title: "One", model: "m", turns: 2, lines: 30, size: "3 KB", changed: "now", rank: 0, to: "/a" }]
        ];
        answer(it, "/f/page", null, later);
        it.tick();
        answer(it, "/f/page", null, later);
        return it.asked.concat(facts(it, "Context"), facts(it, "Page"), it.said.slice(1));
      },
      ["/f/page", "/f/page", "/f/page", 'Context("a", "One", "m", 2, 30, "3 KB", "now", 0, "/a", "", "", "", "")', 'Page("Contexts", "", "", 0, "")']
    ],
    [
      "a star: set at once, and kept; one that can't be kept is taken back",
      function () {
        var posted = [];
        var answers = [];
        var it = page({
          stars: "/f/stars",
          post: function (url, value, done) {
            posted.push(url + " " + JSON.stringify(value));
            answers.push(done);
          }
        });
        answer(it, "/f/page", null, LOG.concat([["+", "Stars", { line: 6 }]]));
        it.view.send(["Starred", ["Said", 3], true]);
        var set = facts(it, "Stars");
        answers.shift()(null);
        it.view.send(["Starred", ["Said", 6], false]);
        answers.shift()("403 Forbidden");
        return posted.concat(set, facts(it, "Stars"), it.said.slice(1));
      },
      [
        '/f/stars {"line":3,"on":true}',
        '/f/stars {"line":6,"on":false}',
        "Stars(3)",
        "Stars(6)",
        "Stars(3)",
        "Stars(6)",
        "wrong: couldn't keep the star: 403 Forbidden"
      ]
    ],
    [
      "the panel shows from the start, as the bar says; a star kept asks for its pins anew, in place of those before",
      function () {
        var answers = [];
        var it = page({
          aside: true,
          stars: "/f/stars",
          pins: "/f/pins",
          post: function (url, value, done) {
            answers.push(done);
          }
        });
        answer(it, "/f/page", null, LOG.concat([["+", "Stars", { line: 3 }], PIN3]));
        var before = facts(it, "Aside").concat(facts(it, "Pin"), facts(it, "Hud"));
        it.view.send(["Starred", ["Said", 6], true]);
        var asked = it.asked.length + " asked";
        answers.shift()(null);
        answer(it, "/f/pins", null, [PIN6]);
        return before.concat(asked, it.asked.slice(1), facts(it, "Pin"), it.said.slice(1));
      },
      [
        "Aside(True)",
        'Pin(3, 1, User, "[user]", "Plan the GUI")',
        "Hud(Side, TopRight)",
        "1 asked",
        "/f/pins",
        'Pin(6, 1, Assistant, "[assistant]", "Done.")'
      ]
    ],
    [
      "the panel's parts start open or folded, as the bar's settings say; a fold that the program asks to keep, the host hears",
      function () {
        var kept = [];
        var it = page({
          aside: true,
          sections: { starred: true, turns: false },
          keep_sections: function (starred, turns) {
            kept.push("keep: starred " + starred + ", turns " + turns);
          }
        });
        answer(it, "/f/page", null, LOG);
        var before = facts(it, "Sections").concat(facts(it, "Panel"));
        it.view.send(["Toggled", ["Pins"], false]);
        return before.concat(kept, facts(it, "Sections"), it.said.slice(1));
      },
      [
        "Sections(True, False)",
        'Panel(Pins, "Starred", True, True, Side, 0)',
        'Panel(TurnList, "Turns", True, False, Side, 1)',
        "keep: starred false, turns false",
        "Sections(True, False)"
      ]
    ],
    [
      "without the settings, the panel's parts open, and a fold to keep goes nowhere",
      function () {
        var it = page({ aside: true });
        answer(it, "/f/page", null, LOG);
        var before = facts(it, "Sections").length + " sections";
        it.view.send(["Toggled", ["TurnList"], false]);
        return [before].concat(facts(it, "Panel"), it.said.slice(1));
      },
      [
        "0 sections",
        'Panel(Pins, "Starred", True, True, Side, 0)',
        'Panel(TurnList, "Turns", True, True, Side, 1)'
      ]
    ],
    [
      "stars kept while the pins come: the page asks once more, after; pins that can't come, the page says why",
      function () {
        var it = page({
          stars: "/f/stars",
          pins: "/f/pins",
          post: function (url, value, done) {
            done(null);
          }
        });
        answer(it, "/f/page", null, LOG.concat([["+", "Stars", { line: 3 }], PIN3]));
        it.view.send(["Starred", ["Said", 6], true]);
        it.view.send(["Starred", ["Said", 3], false]);
        it.view.send(["Starred", ["Said", 3], true]);
        var asked = it.asked.slice(1);
        answer(it, "/f/pins", null, [PIN3, PIN6]);
        var again = it.asked.slice(1 + asked.length);
        var pinned = facts(it, "Pin");
        answer(it, "/f/pins", "503 Service Unavailable", null);
        return asked.concat(again, pinned, facts(it, "Aside").length + " asides", it.said.slice(1));
      },
      [
        "/f/pins",
        "/f/pins",
        'Pin(3, 1, User, "[user]", "Plan the GUI")',
        'Pin(6, 1, Assistant, "[assistant]", "Done.")',
        "0 asides",
        "wrong: couldn't load the starred lines: 503 Service Unavailable"
      ]
    ],
    [
      "a jump asks for the rows around its line; ones that can't come, the page says why",
      function () {
        var it = page();
        answer(it, "/f/page", null, LOG);
        it.view.send(["Jump", 1]);
        it.view.send(["Jump", 1]);
        var asked = it.asked.slice();
        answer(it, "/f/around/1", null, EARLIER);
        it.view.send(["Jump", 2]);
        answer(it, "/f/around/2", "502 Bad Gateway", null);
        return asked.concat(it.asked.slice(asked.length), facts(it, "Reveal"), "kept " + it.kept, it.said.slice(1));
      },
      [
        "/f/page",
        "/f/around/1",
        "/f/around/2",
        "Reveal(RunBox(1), 3, False)",
        "kept 1",
        "wrong: couldn't load the rows around line 2: 502 Bad Gateway"
      ]
    ],
    [
      "a page of tabs: the index's, then those the session kept, each asking for its URLs; the one kept shows",
      function () {
        var it = tabbed({ kept: { tabs: [7, 3], tab: 3 } });
        var asked = it.asked.slice();
        answer(it, "/f/tab/7", null, tabOf(7));
        answer(it, "/f/tab/3", null, tabOf(3));
        var more = it.asked.slice(asked.length);
        // The hidden tab's window comes last, and the title stays the shown one's.
        answer(it, "/f/page/3", null, LOG);
        answer(it, "/f/page/7", null, [["+", "Page", { title: "seven", items: "/f/item/", turns: "/f/turn-page/", first: 1 }]].concat(LOG.slice(1)));
        return asked.concat(more, strip(it, "Open"), strip(it, "Shown"), showing(it), it.addresses, it.kept, it.titles.slice(-1));
      },
      [
        "/f/index",
        "/f/tab/7",
        "/f/tab/3",
        "/f/page/7",
        "/f/page/3",
        'Open(0, "Index", 0)',
        'Open(3, "ctx (3)", 2)',
        'Open(7, "ctx (7)", 1)',
        "Shown(3)",
        "2",
        "/f/c/3",
        "7-3 shows 3",
        "ui-0"
      ]
    ],
    [
      "a click on a link to a context opens its tab, and shows it, where it was; with a modifier key, the browser does as it does",
      function () {
        var it = tabbed();
        answer(it, "/f/index", null, INDEX);
        var link = linkTo(it.holder, "/f/c/7");
        var modified = it.doc.fire(link, "click", { ctrlKey: true });
        var before = it.asked.length;
        it.top = 120;
        var plain = it.doc.fire(link, "click");
        answer(it, "/f/tab/7", null, tabOf(7));
        it.top = 40;
        it.tabs.show(0);
        var back = it.top;
        it.tabs.show(7);
        return [modified.defaultPrevented + " " + before + " " + plain.defaultPrevented, back, it.top].concat(strip(it, "Shown"), showing(it), it.addresses, it.kept);
      },
      [
        "false 1 true",
        120,
        40,
        "Shown(7)",
        "1",
        "/f/",
        "/f/c/7",
        "/f/",
        "/f/c/7",
        " shows 0",
        "7 shows 7",
        "7 shows 0",
        "7 shows 7"
      ]
    ],
    [
      "closing the tab shown shows the next, else the one before; the index can't be closed; a tab that can't come closes, and the page says why",
      function () {
        var it = tabbed({ kept: { tabs: [7, 3, 5], tab: 3 } });
        answer(it, "/f/tab/7", null, tabOf(7));
        answer(it, "/f/tab/3", null, tabOf(3));
        it.tabs.strip.send(["Dismissed", ["TabOf", 3]]);
        var first = strip(it, "Shown");
        answer(it, "/f/tab/5", "404 Not Found", null);
        var second = strip(it, "Shown");
        it.tabs.close(0);
        return first.concat(second, strip(it, "Open"), it.said, it.kept.slice(-1));
      },
      [
        "Shown(5)",
        "Shown(7)",
        'Open(0, "Index", 0)',
        'Open(7, "ctx (7)", 1)',
        "wrong: couldn't open context 5: 404 Not Found",
        "7 shows 7"
      ]
    ],
    [
      "a tab dragged onto another moves there, and the session keeps their order; the index stays first",
      function () {
        var it = tabbed({ kept: { tabs: [7, 3, 5], tab: 7 } });
        it.tabs.strip.send(["Moved", ["TabOf", 5], ["TabOf", 7]]);
        var left = strip(it, "Open").concat(it.kept.slice(-1));
        it.tabs.strip.send(["Moved", ["TabOf", 5], ["TabOf", 3]]);
        it.tabs.move(3, 0);
        it.tabs.move(0, 3);
        return left.concat(strip(it, "Open"), it.kept.slice(-1));
      },
      [
        'Open(0, "Index", 0)',
        'Open(3, "3", 3)',
        'Open(5, "5", 1)',
        'Open(7, "7", 2)',
        "5-7-3 shows 7",
        'Open(0, "Index", 0)',
        'Open(3, "3", 2)',
        'Open(5, "5", 3)',
        'Open(7, "7", 1)',
        "7-3-5 shows 7"
      ]
    ],
    [
      "only the tab shown asks what changed; a log's page opens its tab, which starts at its end",
      function () {
        var it = tabbed({ open: 7 });
        answer(it, "/f/tab/7", null, tabOf(7));
        answer(it, "/f/page/7", null, LOG);
        it.tabs.tick();
        answer(it, "/f/grow/7/6", null, []);
        var asked = it.asked.slice();
        it.tabs.show(0);
        answer(it, "/f/index", null, INDEX);
        it.tabs.tick();
        return asked.concat(it.asked.slice(asked.length), it.ends + " ends", it.titles.slice(-1));
      },
      ["/f/index", "/f/tab/7", "/f/page/7", "/f/grow/7/6", "/f/index", "1 ends", "Contexts"]
    ],
    [
      "a tab that the session left at a line goes back to it once its facts are shown, as the program's Restore, which asks for the rows around it",
      function () {
        var it = tabbed({ kept: { tabs: [3], tab: 3, places: { 3: 6 } } });
        answer(it, "/f/tab/3", null, tabOf(3));
        answer(it, "/f/page/3", null, LOG);
        var shown = { view: it.tabs.shown().view };
        return [it.ends + " ends"].concat(facts(shown, "Jumped"), facts(shown, "Reveal"), it.asked.slice(-1), it.places);
      },
      ["1 ends", "Jumped(6, 1, AtRow)", "Reveal(Said(6), 1, True)", "/f/around/6"]
    ],
    [
      "a tab closed and opened again starts at its end: where the session left it was for the page's start",
      function () {
        var it = tabbed({ kept: { tabs: [3], tab: 3, places: { 3: 6 } } });
        answer(it, "/f/tab/3", null, tabOf(3));
        answer(it, "/f/page/3", null, LOG);
        it.tabs.close(3);
        it.tabs.open(3, true);
        answer(it, "/f/tab/3", null, tabOf(3));
        answer(it, "/f/page/3", null, LOG);
        var shown = { view: it.tabs.shown().view };
        return [it.ends + " ends", facts(shown, "Jumped").length + " jumps"].concat(it.places);
      },
      ["2 ends", "0 jumps", "3 at null"]
    ],
    [
      "a hidden tab goes back to where it was left when it first shows, a run's row opening nothing; one left at its end starts there",
      function () {
        var it = tabbed({ kept: { tabs: [7, 3], tab: 3, places: { 7: 4, 3: "end" } } });
        answer(it, "/f/tab/7", null, tabOf(7));
        answer(it, "/f/tab/3", null, tabOf(3));
        answer(it, "/f/page/3", null, LOG);
        answer(it, "/f/page/7", null, LOG);
        var seven = null;
        it.tabs.each(function (tab) {
          if (tab.n === 7) {
            seven = { view: tab.view };
          }
        });
        var before = [it.ends + " ends", facts(seven, "Jumped").length + " jumps"];
        it.tabs.show(7);
        return before.concat(it.ends + " ends", facts(seven, "Jumped"), facts(seven, "Reveal"), facts(seven, "RunOpen"), wrong(it) + " wrong");
      },
      ["1 ends", "0 jumps", "2 ends", "Jumped(4, 1, AtRow)", "Reveal(RunBox(4), 1, True)", "RunOpen(4, False)", "0 wrong"]
    ],
    [
      "where the tab shown is, the session keeps as a scroll settles, once its facts are shown, and as another tab shows; not the index's; and it forgets a tab's that closes",
      function () {
        var it = tabbed({ kept: { tabs: [7, 3], tab: 3 } });
        answer(it, "/f/index", null, INDEX);
        answer(it, "/f/tab/7", null, tabOf(7));
        answer(it, "/f/tab/3", null, tabOf(3));
        it.at = 2;
        it.tabs.settle();
        answer(it, "/f/page/3", null, LOG);
        answer(it, "/f/page/7", null, LOG);
        it.at = 5;
        it.tabs.settle();
        it.tabs.settle();
        it.at = "end";
        it.tabs.show(7);
        it.at = 3;
        it.tabs.settle();
        it.tabs.show(0);
        it.at = 1;
        it.tabs.settle();
        it.tabs.close(7);
        return it.places;
      },
      ["3 at 5", "3 at end", "7 at 3", "7 at null"]
    ],
    [
      "a place is the line of the first row below the screen's top that a message or a run starts; past a turn's mark, the row after it",
      function () {
        var it = page();
        answer(it, "/f/page", null, LOG);
        var rows = rowsOf(it.view.root);
        var from = function (at) {
          return String(
            contexts.placeOf(it.view, rows, function (row) {
              return rows.indexOf(row) >= at;
            })
          );
        };
        return [rows.length + " rows", from(0), from(2), from(3), from(4)];
      },
      ["4 rows", "3", "4", "6", "null"]
    ],
    [
      "a link in the index to a page of the wiki's opens a tab of the wiki's there, and shows it; again, it shows that tab",
      function () {
        var it = tabbed();
        answer(it, "/f/index", null, INDEX.concat([["+", "Nav", { n: 2, text: "Wiki", to: "/f/w/Index" }]]));
        var click = it.doc.fire(linkTo(it.holder, "/f/w/Index"), "click");
        answer(it, "/f/wfacts/Index", null, WIKI_TAB);
        it.tabs.show(0);
        var again = it.doc.fire(linkTo(it.holder, "/f/w/Index"), "click");
        return [click.defaultPrevented + " " + again.defaultPrevented, showing(it)].concat(strip(it, "Open"), strip(it, "Shown"), it.asked, it.addresses, it.states, it.kept, it.wikis, it.titles.slice(-1));
      },
      [
        "true true",
        1,
        'Open(-1, "Index \u00b7 wiki", 1)',
        'Open(0, "Index", 0)',
        "Shown(-1)",
        "/f/index",
        "/f/wfacts/Index",
        "/f/index",
        "/f/wfacts/Index",
        "/f/",
        "/f/w/Index",
        "/f/",
        "/f/w/Index",
        '{"tab":0}',
        '{"tab":-1,"page":"Index","at":0}',
        '{"tab":0}',
        '{"tab":-1,"page":"Index","at":0}',
        " shows 0",
        "w1 shows w1",
        "w1 shows 0",
        "w1 shows w1",
        '{"w1":{"page":"Index","back":[],"forward":[]}}',
        "Index \u00b7 wiki"
      ]
    ],
    [
      "in a tab of the wiki's, a link to another page takes the tab there, which the browser's history keeps; Back comes back, Forward goes again",
      function () {
        var it = tabbed({ wopen: "Index" });
        answer(it, "/f/index", null, INDEX);
        answer(it, "/f/wfacts/Index", null, WIKI_TAB);
        it.top = 120;
        var click = it.doc.fire(linkTo(it.holder, "/f/w/Notes/Plan"), "click");
        answer(it, "/f/wfacts/Notes/Plan", null, PLAN);
        var tab = it.tabs.shown();
        var there = where(tab);
        var top = it.top;
        it.tabs.popped({ tab: -1, page: "Index", at: 0 });
        var back = where(tab);
        it.tabs.popped({ tab: -1, page: "Notes/Plan", at: 1 });
        return [click.defaultPrevented, there, top, back, where(tab)].concat(strip(it, "Open"), it.pushed, it.asked, it.wikis, it.titles.slice(-1));
      },
      [
        true,
        "-1 at Notes/Plan, back Index, forward ",
        0,
        "-1 at Index, back , forward Notes/Plan",
        "-1 at Notes/Plan, back Index, forward ",
        'Open(-1, "Notes/Plan \u00b7 wiki", 1)',
        'Open(0, "Index", 0)',
        '/f/w/Notes/Plan {"tab":-1,"page":"Notes/Plan","at":1}',
        "/f/index",
        "/f/wfacts/Index",
        "/f/wfacts/Notes/Plan",
        "/f/wfacts/Index",
        "/f/wfacts/Notes/Plan",
        '{"w1":{"page":"Index","back":[],"forward":[]}}',
        '{"w1":{"page":"Notes/Plan","back":["Index"],"forward":[]}}',
        '{"w1":{"page":"Index","back":[],"forward":["Notes/Plan"]}}',
        '{"w1":{"page":"Notes/Plan","back":["Index"],"forward":[]}}',
        "Notes/Plan \u00b7 wiki"
      ]
    ],
    [
      "with Cmd or Ctrl, or the middle button, a link in a tab of the wiki's opens a new one there, behind; with Shift too, it shows; another button, the browser's",
      function () {
        var it = tabbed({ wopen: "Index" });
        answer(it, "/f/index", null, INDEX);
        answer(it, "/f/wfacts/Index", null, WIKI_TAB);
        var link = linkTo(it.holder, "/f/w/Notes/Plan");
        var clicks = [
          it.doc.fire(link, "click", { ctrlKey: true }),
          it.doc.fire(link, "auxclick", { button: 1 }),
          it.doc.fire(link, "click", { metaKey: true, shiftKey: true }),
          it.doc.fire(link, "auxclick", { button: 2 }),
          it.doc.fire(link, "click", { shiftKey: true })
        ];
        return [clicks.map(function (event) {
          return event.defaultPrevented;
        }).join(" ")].concat(strip(it, "Open"), strip(it, "Shown"), it.kept, it.pushed.length + " pushed", it.asked);
      },
      [
        "true true true false false",
        'Open(-4, "Notes/Plan \u00b7 wiki", 4)',
        'Open(-3, "Notes/Plan \u00b7 wiki", 3)',
        'Open(-2, "Notes/Plan \u00b7 wiki", 2)',
        'Open(-1, "Index \u00b7 wiki", 1)',
        'Open(0, "Index", 0)',
        "Shown(-4)",
        "w1 shows w1",
        "w1-w2 shows w1",
        "w1-w2-w3 shows w1",
        "w1-w2-w3-w4 shows w4",
        "0 pushed",
        "/f/index",
        "/f/wfacts/Index",
        "/f/wfacts/Notes/Plan",
        "/f/wfacts/Notes/Plan",
        "/f/wfacts/Notes/Plan"
      ]
    ],
    [
      "a link in a tab of the wiki's to a line of a context's log opens its tab, which goes to the line, as a jump does; with Cmd or Ctrl, to a turn, behind, until it shows",
      function () {
        var it = tabbed({ wopen: "Index" });
        answer(it, "/f/index", null, INDEX);
        answer(it, "/f/wfacts/Index", null, WIKI_TAB);
        var click = it.doc.fire(linkTo(it.holder, "/f/c/7#L5"), "click");
        answer(it, "/f/tab/7", null, tabOf(7));
        answer(it, "/f/page/7", null, LOG);
        var shown = strip(it, "Shown").concat(it.asked.slice(2));
        var other = tabbed({ wopen: "Index" });
        answer(other, "/f/index", null, INDEX);
        answer(other, "/f/wfacts/Index", null, WIKI_TAB.concat([["+", "Back", { n: 1, name: "ctx (7)", to: "/f/c/7#turn-1" }]]));
        var behind = other.doc.fire(linkTo(other.holder, "/f/c/7#turn-1"), "click", { ctrlKey: true });
        answer(other, "/f/tab/7", null, tabOf(7));
        answer(other, "/f/page/7", null, LOG);
        var before = other.asked.slice(2).join(" ");
        other.tabs.show(7);
        return [click.defaultPrevented, behind.defaultPrevented].concat(shown, it.addresses.slice(-1), before, other.asked.slice(4), strip(other, "Shown"));
      },
      [
        true,
        true,
        "Shown(7)",
        "/f/tab/7",
        "/f/page/7",
        "/f/around/5",
        "/f/c/7",
        "/f/tab/7 /f/page/7",
        "/f/around/3",
        "/f/grow/7/6",
        "Shown(7)"
      ]
    ],
    [
      "a log's page whose address names a line, or a turn, opens its tab there, as a jump does",
      function () {
        var it = tabbed({ open: 7, jump: { turn: 1 } });
        answer(it, "/f/index", null, INDEX);
        answer(it, "/f/tab/7", null, tabOf(7));
        answer(it, "/f/page/7", null, LOG);
        return it.asked.concat(strip(it, "Shown"), it.addresses);
      },
      [
        "/f/index",
        "/f/tab/7",
        "/f/page/7",
        "/f/around/3",
        "Shown(7)",
        "/f/c/7"
      ]
    ],
    [
      "the wiki's tabs that the session kept come back, each at its page, with its history, in its place among the tabs; a word that names none, or isn't one, is left out",
      function () {
        var it = tabbed({ kept: { tabs: ["7", "w2", "w9", "x", "w0"], tab: "w2", wiki: { w2: { page: "Notes/Plan", back: ["Index", 5, ""], forward: [] } } } });
        answer(it, "/f/index", null, INDEX);
        var tab = it.tabs.shown();
        var kept = where(tab);
        it.tabs.popped({ tab: -2, page: "Index", at: 0 });
        var fresh = it.tabs.wiki("Other", false);
        return [kept, where(tab), fresh.n].concat(strip(it, "Open"), strip(it, "Shown"), it.asked, it.addresses, it.kept, it.wikis);
      },
      [
        "-2 at Notes/Plan, back Index, forward ",
        "-2 at Index, back , forward Notes/Plan",
        -3,
        'Open(-3, "Other \u00b7 wiki", 3)',
        'Open(-2, "Index \u00b7 wiki", 2)',
        'Open(0, "Index", 0)',
        'Open(7, "7", 1)',
        "Shown(-2)",
        "/f/index",
        "/f/tab/7",
        "/f/wfacts/Notes/Plan",
        "/f/wfacts/Index",
        "/f/wfacts/Other",
        "/f/w/Notes/Plan",
        "7-w2 shows w2",
        "7-w2-w3 shows w2",
        '{"w2":{"page":"Index","back":[],"forward":["Notes/Plan"]}}',
        '{"w2":{"page":"Index","back":[],"forward":["Notes/Plan"]},"w3":{"page":"Other","back":[],"forward":[]}}'
      ]
    ],
    [
      "a page of the wiki's that the page's address names shows in the tab that has it, else in a new one",
      function () {
        var kept = { tabs: ["w1"], tab: "0", wiki: { w1: { page: "Notes/Plan", back: [], forward: [] } } };
        var has = tabbed({ wopen: "Notes/Plan", kept: kept });
        var fresh = tabbed({ wopen: "/Other/A page/", kept: kept });
        return [].concat(strip(has, "Open"), strip(has, "Shown"), has.wikis.length + " kept", strip(fresh, "Open"), strip(fresh, "Shown"), fresh.wikis, fresh.addresses, fresh.asked);
      },
      [
        'Open(-1, "Notes/Plan \u00b7 wiki", 1)',
        'Open(0, "Index", 0)',
        "Shown(-1)",
        "0 kept",
        'Open(-2, "Other/A page \u00b7 wiki", 2)',
        'Open(-1, "Notes/Plan \u00b7 wiki", 1)',
        'Open(0, "Index", 0)',
        "Shown(-2)",
        '{"w1":{"page":"Notes/Plan","back":[],"forward":[]},"w2":{"page":"Other/A page","back":[],"forward":[]}}',
        "/f/w/Other/A%20page",
        "/f/index",
        "/f/wfacts/Notes/Plan",
        "/f/wfacts/Other/A%20page"
      ]
    ],
    [
      "a link's page, whose name holds a space, goes in the tab's addresses encoded, a part at a time; an answer for the page that the tab left goes nowhere",
      function () {
        var it = tabbed({ wopen: "Index" });
        answer(it, "/f/index", null, INDEX);
        answer(it, "/f/wfacts/Index", null, WIKI_TAB.concat([["+", "Back", { n: 1, name: "Notes/A plan", to: "/f/w/Notes/A%20plan" }]]));
        var click = it.doc.fire(linkTo(it.holder, "/f/w/Notes/A%20plan"), "click");
        it.tabs.popped({ tab: -1, page: "Index", at: 0 });
        answer(it, "/f/wfacts/Index", null, WIKI_TAB);
        answer(it, "/f/wfacts/Notes/A%20plan", null, [["+", "Page", { title: "Notes/A plan \u00b7 wiki", name: "Notes/A plan", text: "# A plan", links: "" }]]);
        return [click.defaultPrevented, where(it.tabs.shown())].concat(it.pushed, it.asked, it.titles.slice(-1));
      },
      [
        true,
        "-1 at Index, back , forward Notes/A plan",
        '/f/w/Notes/A%20plan {"tab":-1,"page":"Notes/A plan","at":1}',
        "/f/index",
        "/f/wfacts/Index",
        "/f/wfacts/Notes/A%20plan",
        "/f/wfacts/Index",
        "Index \u00b7 wiki"
      ]
    ],
    [
      "Back or Forward to a tab that closed since opens it again, at its page; a state that isn't one of the tabs' changes nothing",
      function () {
        var it = tabbed({ wopen: "Index" });
        answer(it, "/f/index", null, INDEX);
        it.tabs.close(-1);
        var closed = strip(it, "Open").join(" ");
        [null, 5, { tab: "w1" }, { tab: -1.5, page: "Index" }, { tab: -1, page: "" }, { tab: -1 }].forEach(function (state) {
          it.tabs.popped(state);
        });
        var still = strip(it, "Open").join(" ");
        it.tabs.popped({ tab: -1, page: "Notes/Plan", at: 3 });
        var tab = it.tabs.shown();
        it.tabs.popped({ tab: -1, page: "Index", at: -1 });
        return [closed, still, where(tab)].concat(strip(it, "Shown"), it.asked, it.wikis);
      },
      [
        'Open(0, "Index", 0)',
        'Open(0, "Index", 0)',
        "-1 at Index, back , forward ",
        "Shown(-1)",
        "/f/index",
        "/f/wfacts/Index",
        "/f/index",
        "/f/wfacts/Notes/Plan",
        "/f/wfacts/Index",
        '{"w1":{"page":"Index","back":[],"forward":[]}}',
        "{}",
        '{"w1":{"page":"Notes/Plan","back":[],"forward":[]}}',
        '{"w1":{"page":"Index","back":[],"forward":[]}}'
      ]
    ],
    [
      "a tab of the wiki's goes back 50 pages at most; the session keeps 16 of the wiki's tabs at most, in 15 KB at most, the farthest pages of the history that takes the most giving up theirs first",
      function () {
        var it = tabbed({ wopen: "P0" });
        for (var i = 1; i <= 60; i++) {
          it.tabs.go(-1, "P" + i);
        }
        var tab = it.tabs.shown();
        var long = [];
        var wide = it.tabs.wiki("L0", true);
        for (var j = 1; j <= 20; j++) {
          long.push("L" + j + new Array(1001).join("x"));
          it.tabs.go(wide.n, long[j - 1]);
        }
        var kept = JSON.parse(it.wikis[it.wikis.length - 1]);
        var size = it.wikis[it.wikis.length - 1].length;
        for (var k = 0; k < 16; k++) {
          it.tabs.wiki("T" + k, false);
        }
        var many = JSON.parse(it.wikis[it.wikis.length - 1]);
        return [
          tab.back.length + " back, from " + tab.back[0],
          kept.w1.back.length + " back in w1, from " + kept.w1.back[0],
          kept.w2.back.length + " back in w2, from " + kept.w2.back[0].slice(0, 4),
          size <= 15 * 1024,
          Object.keys(many).join(" ")
        ];
      },
      [
        "50 back, from P10",
        "50 back in w1, from P10",
        "13 back in w2, from L7xx",
        true,
        "w3 w4 w5 w6 w7 w8 w9 w10 w11 w12 w13 w14 w15 w16 w17 w18"
      ]
    ],
    [
      "a context's label and tags kept: posted, its tags as words, in lowercase, once each; then the index's facts asked for anew, once more if a request was out; one that can't be kept, the page says why",
      function () {
        var keepable = [
          ["+", "Page", { title: "Contexts" }],
          ["+", "Context", { id: "a", title: "One", model: "m", turns: 2, lines: 30, size: "3 KB", changed: "now", rank: 0, to: "/a", label: "", tags: "old", keep: "/roots/a" }]
        ];
        var posted = [];
        var answers = [null, null, "400 Bad Request"];
        var it = page({
          grow: null,
          post: function (url, value, done) {
            posted.push(url + " " + JSON.stringify(value));
            done(answers.shift());
          }
        });
        answer(it, "/f/page", null, keepable);
        var save = function (tags) {
          it.view.send(["Edit", "", "a"]);
          if (tags !== null) {
            it.view.send(["Edited", ["TagsField", "a"], tags]);
          }
          it.view.send(["Save", "a"]);
        };
        save("UI, glui ui");
        save(null); // while the facts are asked for anew
        var asked = it.asked.length;
        answer(it, "/f/page", null, keepable);
        save("Not a tag!");
        return posted.concat(asked + " asked", it.asked.length + " asked", wrong(it) + " wrong", it.said.slice(-1));
      },
      [
        '/roots/a {"label":"","tags":["ui","glui"]}',
        '/roots/a {"label":"","tags":["old"]}',
        '/roots/a {"label":"","tags":["not","a","tag!"]}',
        "2 asked",
        "3 asked",
        "1 wrong",
        "wrong: couldn't keep the label and tags: 400 Bad Request"
      ]
    ],
    [
      "a place can be a compaction's row, a row alone, as well as a message's or a run's",
      function () {
        var it = page();
        answer(it, "/f/page", null, LOG.concat([
          ["+", "Chunk", { first: 7, last: 7 }],
          ["+", "Lone", { line: 7, turn: 1 }],
          ["+", "Item", { line: 7, run: 7, tone: "Normal", label: "[compaction]", gist: "x", body: false }]
        ]));
        var rows = rowsOf(it.view.root);
        return [rows.length + " rows", String(contexts.placeOf(it.view, rows, function (row) {
          return rows.indexOf(row) >= 4;
        }))];
      },
      ["5 rows", "7"]
    ],
    [
      "an assistant's messages as Markdown writes them, as the bar says, from the start",
      function () {
        var it = page({ formatting: true });
        answer(it, "/f/page", null, LOG);
        return facts(it, "Formatting").concat(facts(it, "Prose"), facts(it, "Code").length + " code");
      },
      ["Formatting(True)", 'Prose(SaidText(6), "Done.", "", Said(6), 1)', "1 code"]
    ],
    [
      "a page of the wiki's: a search asks for what it found, which takes the place of the last search's; an answer to a search older than the last is dropped; one that can't come says why",
      function () {
        var it = page({ program: CONTEXTS_TESTS.wiki, grow: undefined, found: "/f/found/{text}" });
        answer(it, "/f/page", null, WIKI);
        var seek = function (text) {
          it.view.send(["Edited", ["SearchField"], text]);
          it.view.send(["Find"]);
        };
        seek("a b");
        seek("c");
        answer(it, "/f/found/a%20b", null, [
          ["+", "Found", { n: 0, to: "/w/a", text: "a" }],
          ["+", "FoundAll", { query: "a b", count: 1 }]
        ]);
        var dropped = facts(it, "Found").length + " found";
        answer(it, "/f/found/c", null, [
          ["+", "Found", { n: 0, to: "/w/c", text: "c" }],
          ["+", "FoundAll", { query: "c", count: 1 }]
        ]);
        var shown = facts(it, "Found").concat(facts(it, "FoundAll"));
        seek("d");
        answer(it, "/f/found/d", "503 Service Unavailable", null);
        return it.asked.slice(1).concat(dropped, shown, facts(it, "Found").length + " found",
          facts(it, "FoundAll").length + " all", facts(it, "SearchFailed"), it.said.slice(1));
      },
      [
        "/f/found/a%20b",
        "/f/found/c",
        "/f/found/d",
        "0 found",
        'Found(0, "/w/c", "c")',
        'FoundAll("c", 1)',
        "0 found",
        "0 all",
        'SearchFailed("d", "503 Service Unavailable")'
      ]
    ],
    [
      "a change's diff, which the program asks for as the change opens: one that the answer says failed goes as it's asked for again",
      function () {
        var it = page({ program: CONTEXTS_TESTS.wiki, grow: undefined, diff: "/f/diff/{id}" });
        answer(it, "/f/page", null, WIKI);
        it.view.send(["Toggled", ["RevBox", 0], true]);
        answer(it, "/f/diff/none-aaaa", null, [["+", "DiffFailed", { id: "none-aaaa", why: "its blob is gone" }]]);
        var failed = facts(it, "DiffFailed");
        it.view.send(["Toggled", ["RevBox", 0], true]);
        var again = facts(it, "DiffFailed").length + " failed";
        answer(it, "/f/diff/none-aaaa", null, [["+", "Diff", { id: "none-aaaa", text: "+one", diff: true }]]);
        return it.asked.slice(1).concat(failed, again, facts(it, "Diff"), it.said.slice(1));
      },
      [
        "/f/diff/none-aaaa",
        "/f/diff/none-aaaa",
        'DiffFailed("none-aaaa", "its blob is gone")',
        "0 failed",
        'Diff("none-aaaa", "+one", True)'
      ]
    ],
    [
      "facts that can't come: the page says why",
      function () {
        var it = page();
        answer(it, "/f/page", "500 Internal Server Error", null);
        return it.said;
      },
      ["wrong: couldn't load the page: 500 Internal Server Error"]
    ],
    [
      "Log look is deprecated and hidden; sidebar setting is exported",
      function () {
        return [
          "LOOKS=" + String(contexts.LOOKS),
          "SIDEBAR=" + contexts.SIDEBAR.map(function (p) { return p[0]; }).join(",")
        ];
      },
      ["LOOKS=undefined", "SIDEBAR=open,collapsed"]
    ],
    [
      "summarizeIndex and applyIndexFilter filter rows by text and state hue, hiding empty tag and node headers",
      function () {
        var indexSteps = [
          ["+", "Page", { title: "Root contexts" }],
          ["+", "Tag", { name: "ml", rank: 0, count: 1 }],
          ["+", "Tag", { name: "ui", rank: 1, count: 1 }],
          ["+", "Context", { id: "a (1)", title: "Train model", model: "gpt", turns: 1, lines: 10, size: "1K", changed: "now", rank: 0, to: "/c/1", label: "trainer", tags: "ml", keep: "/roots/1", node: "" }],
          ["+", "Tagged", { id: "a (1)", tag: "ml" }],
          ["+", "Activity", { id: "a (1)", hue: "Green", why: "running" }],
          ["+", "Context", { id: "b (2)", title: "Sidebar CSS", model: "claude", turns: 2, lines: 20, size: "2K", changed: "now", rank: 1, to: "/c/2", label: "web", tags: "ui", keep: "/roots/2", node: "" }],
          ["+", "Tagged", { id: "b (2)", tag: "ui" }],
          ["+", "Activity", { id: "b (2)", hue: "Yellow", why: "waiting" }],
          ["+", "Context", { id: "c (3)", title: "Untagged idle", model: "gpt", turns: 1, lines: 5, size: "1K", changed: "now", rank: 2, to: "/c/3", label: "", tags: "", keep: "/roots/3", node: "" }],
          ["+", "Node", { name: "gpu-1", rank: 3, title: "gpu-1: 1 root context", reached: true, to: "/n/gpu-1/lem/" }],
          ["+", "Context", { id: "gpu-1/r (4)", title: "Eval job", model: "gpt", turns: 3, lines: 30, size: "3K", changed: "now", rank: 4, to: "/n/gpu-1/c/4", label: "", tags: "", keep: "", node: "gpu-1" }],
          ["+", "Activity", { id: "gpu-1/r (4)", hue: "Red", why: "failed" }]
        ];
        var it = page({ grow: null });
        var meta = null;
        it = page({
          grow: null,
          on_facts: function (steps) {
            meta = contexts.summarizeIndex(steps);
          }
        });
        answer(it, "/f/page", null, indexSteps);
        var hiddenIds = function () {
          var out = [];
          it.view.elements.forEach(function (w, el) {
            var cls = el.getAttribute("class") || "";
            if (cls.split(/\s+/).indexOf("contexts-filtered-out") >= 0) {
              out.push(Array.isArray(w.id) ? w.id.join(":") : String(w.id));
            }
          });
          out.sort();
          return out.join(",");
        };
        var r1 = contexts.applyIndexFilter(it.view, meta, { text: "", hue: "Green" });
        var h1 = hiddenIds();
        var r2 = contexts.applyIndexFilter(it.view, meta, { text: "eval", hue: "all" });
        var h2 = hiddenIds();
        var r3 = contexts.applyIndexFilter(it.view, meta, { text: "", hue: "all" });
        var h3 = hiddenIds();
        return [
          "counts=" + [meta.counts.all, meta.counts.Green, meta.counts.Yellow, meta.counts.Red, meta.counts.Gray, meta.localCount, meta.nodes[0].count].join("/"),
          "r1=" + r1.shown + "/" + r1.total + " hidden=" + h1,
          "r2=" + r2.shown + "/" + r2.total + " hidden=" + h2,
          "r3=" + r3.shown + "/" + r3.total + " hidden=" + h3
        ];
      },
      [
        "counts=4/1/1/1/1/3/1",
        "r1=1/4 hidden=Ctx::c (3),Ctx::gpu-1/r (4),Ctx:ui:b (2),NodeRow:gpu-1,TagRow:ui,UntaggedRow",
        "r2=1/4 hidden=Ctx::c (3),Ctx:ml:a (1),Ctx:ui:b (2),TagRow:ml,TagRow:ui,UntaggedRow",
        "r3=4/4 hidden="
      ]
    ],
    [
      "tabs notifies on_tabs and on_index and exposes ordered() for sidebar sync",
      function () {
        var doc = new standInDom.Document();
        var events = [];
        var indexSeen = [];
        var waiting = new Map();
        var strip = contexts.tabs({
          holder: doc.createElement("div"),
          strip: doc.createElement("div"),
          program: CONTEXTS_TESTS.program,
          strip_program: CONTEXTS_TESTS.tabs,
          index: "/f/index",
          tab: "/f/tab/{id}",
          log: "/c/{id}",
          home: "/",
          kept: { tabs: [], tab: "0", places: {} },
          keep_tabs: function () {},
          keep_place: function () {},
          at: function () { return null; },
          get: function (url, done) { waiting.set(url, done); },
          status: function () {},
          settings: function () { return {}; },
          title: function () {},
          address: function () {},
          showing: function () {},
          top: function () { return 0; },
          go: function () {},
          end: function () {},
          keep: function (r, u) { u(); },
          on_tabs: function (list, cur) {
            events.push(list.map(function (t) { return t.n + ":" + t.title; }).join(",") + "@" + (cur ? cur.n : "-"));
          },
          on_index: function (steps) {
            indexSeen.push(steps.length);
          }
        });
        waiting.get("/f/index")(null, [["+", "Page", { title: "Root contexts" }]]);
        strip.open(5, true);
        waiting.get("/f/tab/5")(null, { id: "5", title: "ctx-5", facts: "/f/c/5" });
        strip.close(5);
        return [
          "index=" + indexSeen.join(","),
          "ordered=" + strip.ordered().map(function (t) { return t.n; }).join(","),
          "last=" + events[events.length - 1],
          "sawTitle=" + events.some(function (e) { return e.indexOf("5:ctx-5") >= 0; })
        ];
      },
      ["index=1", "ordered=0", "last=0:Index@0", "sawTitle=true"]
    ]
  ];

  cases.forEach(function (c) {
    var got;
    try {
      got = c[1]().join("\n");
    } catch (e) {
      got = tap.error(e);
    }
    var want = c[2].join("\n");
    tap.report(c[0], got === want ? null : "the case gives\n" + got + "\nnot\n" + want);
  });
  tap.finish();
})();
