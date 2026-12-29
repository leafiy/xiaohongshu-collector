// X (Twitter). Needs common.js before it and run.js after it (see common.js).
//
// The search page asks X for about 20 posts at a time (SearchTimeline requests) and asks for more
// while it is scrolled. The collector reads those answers as the page receives them (Network
// events), which sends nothing extra to X; it opens neither posts nor profiles.

const HOME = "https://x.com";

// Stop at once on a login wall or a restricted account; never try to get around them.
async function gate(page) {
  const state = await page.evaluate(() => {
    if (!/(^|\.)(x|twitter)\.com$/.test(location.hostname)) return "";
    const path = location.pathname;
    if (/^\/(login|i\/flow\/(login|signup))\b/.test(path) || document.querySelector('[data-testid="loginButton"]')) return "login";
    if (/^\/account\/(access|suspended)/.test(path)) return "restriction";
    // A verification page is short; result pages are long and may quote anything.
    const text = document.body ? document.body.innerText : "";
    if (text.length < 800 && /Verify you are human|confirm you.?re human|unusual (login )?activity|确认你是真人|验证您是真人|异常活动/i.test(text)) {
      return "restriction";
    }
    return "";
  });
  if (state) throw stop(state);
}

// ---- reading an answer

// Fields X keeps in `legacy` are moving to the object itself: look in both.
const flat = (object) => ({ ...(object && object.legacy), ...object });

function unwrap(result) {
  const post = result && result.tweet ? result.tweet : result; // TweetWithVisibilityResults
  return post && post.rest_id && (post.legacy || post.full_text) ? post : null; // else deleted or withheld
}

// The text as written: links in full, the links to the post's own media dropped.
function textOf(post) {
  const note = (((post.note_tweet || {}).note_tweet_results || {}).result) || null;
  const own = post.entities || {};
  let text = (note && note.text) || post.full_text || "";
  const links = [...(own.urls || []), ...((note && note.entity_set && note.entity_set.urls) || [])];
  for (const link of links) {
    if (link.url && link.expanded_url) text = text.split(link.url).join(link.expanded_url);
  }
  for (const media of [...(own.media || []), ...((post.extended_entities || {}).media || [])]) {
    if (media.url) text = text.split(media.url).join("");
  }
  return text.replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&").trim();
}

function authorOf(post) {
  const user = (((post.core || {}).user_results || {}).result) || {};
  const all = flat(user);
  const kind = all.verified_type || (user.verification || {}).verified_type || "";
  const followers = (user.relationship_counts || {}).followers ?? all.followers_count;
  return {
    user_id: String(user.rest_id || ""),
    author: (user.core || {}).screen_name || all.screen_name || "",
    author_name: (user.core || {}).name || all.name || "",
    author_followers: typeof followers === "number" ? followers : null,
    // Gold: companies; grey: governments; blue: subscribers and people X verified.
    verified: kind === "Business" || kind === "Government" ? "enterprise" : user.is_blue_verified ? "official" : "",
    verified_label: kind === "Business" ? "金标（企业、机构）" : kind === "Government" ? "灰标（政府）" : user.is_blue_verified ? "蓝标" : "",
  };
}

function mediaOf(post) {
  const items = (post.extended_entities || {}).media || (post.entities || {}).media || [];
  return items.filter((item) => item.media_url_https).map((item) => {
    const match = item.media_url_https.match(/^(.*)\.(jpg|jpeg|png|webp)$/i);
    // The page plays a video as a stream; these are the same clip as one file, the best one first.
    const clips = ((item.video_info || {}).variants || []).filter((v) => v.content_type === "video/mp4" && v.url)
      .sort((a, b) => (b.bitrate || 0) - (a.bitrate || 0));
    return {
      kind: item.type === "video" ? "video" : item.type === "animated_gif" ? "gif" : "photo",
      image: match ? `${match[1]}?format=${match[2].toLowerCase()}&name=large` : item.media_url_https,
      video: clips.length ? clips[0].url : "",
    };
  });
}

function readPost(result) {
  const raw = unwrap(result);
  if (!raw) return null;
  const post = flat(raw);
  const count = (value) => (typeof value === "number" ? value : /^\d+$/.test(value || "") ? Number(value) : null);
  const media = mediaOf(post);
  const has = (kind) => media.some((item) => item.kind === kind);
  const text = textOf(post);
  const quoted = unwrap((post.quoted_status_result || {}).result);
  const quotedPost = quoted && flat(quoted);
  return {
    id: String(post.rest_id),
    text,
    type: has("video") ? "video" : has("gif") ? "gif" : media.length ? "image" : "text",
    lang: post.lang || "",
    tags: [...new Set(text.match(/[#＃][\p{L}\p{N}\p{M}_]+/gu) || [])],
    replies: count(post.reply_count), reposts: count(post.retweet_count), quotes: count(post.quote_count),
    likes: count(post.favorite_count), bookmarks: count(post.bookmark_count), views: count((post.views || {}).count),
    created_at: post.created_at || "",
    source: String(post.source || "").replace(/<[^>]*>/g, "").trim(),
    location: (post.place || {}).full_name || "",
    reply_to_post_id: post.in_reply_to_status_id_str || "",
    reply_to_author: post.in_reply_to_screen_name || "",
    ...authorOf(post),
    media,
    quote: quoted ? { id: String(quoted.rest_id), author: authorOf(quotedPost).author, text: textOf(quotedPost) }
      : post.quoted_status_id_str ? { id: post.quoted_status_id_str, author: "", text: "" } : null,
  };
}

// The posts of one SearchTimeline answer, advertisements left out; null if it holds no timeline.
function readAnswer(body) {
  const data = JSON.parse(body);
  const find = (value, depth) => {
    if (!value || typeof value !== "object" || depth > 8) return null;
    if (Array.isArray(value.instructions)) return value.instructions;
    for (const child of Object.values(value)) {
      const found = find(child, depth + 1);
      if (found) return found;
    }
    return null;
  };
  const instructions = find(data.data, 0);
  if (!instructions) {
    const problem = (data.errors || [])[0] || {};
    if (problem.code === 88) throw stop("restriction"); // rate limit exceeded
    if (problem.code === 32) throw stop("login");       // could not authenticate
    return null;
  }
  const entries = instructions.flatMap((step) => step.entries || (step.entry ? [step.entry] : []));
  return entries.map((entry) => {
    const item = (entry.content || {}).itemContent;
    if (!String(entry.entryId).startsWith("tweet-") || !item || item.promotedMetadata) return null;
    return readPost((item.tweet_results || {}).result);
  }).filter(Boolean);
}

// ---- operations

// One screen of results, newest first: { posts, last }. `page` 1 opens the search, later ones
// scroll on. `last` is true once X has no more posts for the keyword.
async function searchPage() {
  const [search] = await tabs(1);
  // Scroll on only while the tab still shows this search (it may have been closed and replaced).
  const continuing = Number(input.page) > 1 && await search.evaluate(() =>
    location.pathname === "/search" ? new URLSearchParams(location.search).get("q") : null) === input.kw;
  const requests = new Map(); // SearchTimeline requests by id: { status, done, read }
  const posts = new Map();
  let answers = 0, unreadable = 0, changedAt = Date.now(), scrolledAt = 0;

  // Scroll to the end, or press the button X shows when loading more has failed.
  const scroll = async () => {
    scrolledAt = Date.now();
    await search.evaluate(() => {
      const column = document.querySelector('[data-testid="primaryColumn"]') || document.body;
      const retry = [...column.querySelectorAll('button, [role="button"]')]
        .find((e) => /^(重试|重新加载|Retry|Try again)$/i.test((e.innerText || "").trim()));
      if (retry) retry.click();
      else window.scrollTo(0, document.documentElement.scrollHeight);
    });
  };
  const receive = async () => {
    for (const event of await search.events()) {
      const p = event.params || {};
      if (event.method === "Network.requestWillBeSent" && p.request
        && p.request.method !== "OPTIONS" && /\/SearchTimeline\b/.test(p.request.url)) {
        requests.set(p.requestId, { status: 0, done: false, read: false });
        changedAt = Date.now();
      }
      const request = requests.get(p.requestId);
      if (!request) continue;
      if (event.method === "Network.responseReceived") request.status = p.response.status;
      if (event.method === "Network.loadingFinished") request.done = true;
      if (event.method === "Network.loadingFailed") { request.done = request.read = true; unreadable += 1; }
    }
    for (const [id, request] of requests) {
      if (!request.done || request.read) continue;
      request.read = true;
      changedAt = Date.now();
      if (request.status === 429) throw stop("restriction");
      if (request.status === 401) throw stop("login");
      let found = null;
      if (request.status < 400) {
        let body = "";
        try {
          const answer = await search.cdp("Network.getResponseBody", { requestId: id });
          body = answer.base64Encoded ? Buffer.from(answer.body, "base64").toString("utf8") : answer.body || "";
        } catch {
          // The browser no longer has it; counted as unreadable below.
        }
        if (body.startsWith("{")) found = readAnswer(body);
      }
      if (!found) { unreadable += 1; continue; }
      answers += 1;
      for (const post of found) posts.set(post.id, post);
    }
  };

  await search.cdp("Network.enable", { maxResourceBufferSize: 20000000, maxTotalBufferSize: 50000000 });
  try {
    await search.events(); // drop what happened before
    if (continuing) {
      await gate(search);
      await scroll();
    } else {
      await search.goto(HOME + "/search?q=" + encodeURIComponent(input.kw) + "&src=typed_query&f=live", { timeout: 45000 });
    }
    const deadline = Date.now() + 25000;
    while (true) {
      await delay(1000);
      await receive();
      await gate(search);
      const waiting = [...requests.values()].some((request) => !request.done);
      // The page may ask for the next posts right after the first: an answer that arrives once
      // this script has ended is lost, so return only when it has been quiet for a moment.
      const quiet = !waiting && Date.now() - changedAt > 2500;
      if (posts.size && (quiet || Date.now() >= deadline)) return { posts: [...posts.values()], last: false };
      // An answer without posts: nothing found, or the end. While scrolling on, ask twice.
      if (quiet && answers >= (continuing ? 2 : 1)) return { posts: [], last: true };
      if (Date.now() >= deadline) break;
      if (continuing && !waiting && Date.now() - scrolledAt > 6000) await scroll();
    }
    // X stops asking at the end of the results.
    if (continuing && !unreadable && (answers || !requests.size)) return { posts: [], last: true };
    // Say what the page shows instead, so a restriction this script does not recognise is visible.
    const shown = await search.evaluate(() =>
      (location.pathname + " " + document.body.innerText).replace(/\s+/g, " ").trim().slice(0, 120));
    throw stop("search_timeout|" + shown);
  } finally {
    try { await search.cdp("Network.disable"); } catch { /* the page may be gone */ }
  }
}

// The login space shows x.com; the console reads the login state from it.
async function loginState() {
  const [page] = await tabs(1);
  await page.goto(HOME + "/home", { timeout: 45000 });
  let state = "unknown";
  for (let i = 0; i < 6 && state === "unknown"; i += 1) {
    await delay(2000);
    state = await page.evaluate(() => {
      const path = location.pathname;
      if (/^\/account\/(access|suspended)/.test(path)) return "verify";
      if (document.querySelector('[data-testid="SideNav_AccountSwitcher_Button"], [data-testid="AppTabBar_Profile_Link"]')) return "ok";
      if (/^\/(login|i\/flow\/(login|signup))\b/.test(path)
        || document.querySelector('[data-testid="loginButton"], a[href="/login"]')) return "login";
      return "unknown";
    });
  }
  // Leave the page to the user when they have to log in or verify there.
  if (state !== "ok") await task.handOff();
  return state;
}

// Opens the login page in the login space and gives the space to the user to log in.
async function loginOpen() {
  const [page] = await tabs(1);
  await page.goto(HOME + "/login", { timeout: 45000 });
  await task.handOff();
  return true;
}

const OPS = { search: searchPage, login: loginState, login_open: loginOpen };
