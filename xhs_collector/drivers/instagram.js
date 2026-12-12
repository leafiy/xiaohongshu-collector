// Instagram. Needs common.js before it and run.js after it (see common.js).
//
// Keyword search shows a grid of post links that keeps loading while scrolled; the page keeps only
// about 50 of them at a time. A post page, loaded whole, embeds the post as JSON. A profile page
// loads its user data with a GraphQL request: the collector reads that response as the page
// receives it (Network events), which sends nothing extra to Instagram.

const HOME = "https://www.instagram.com";

// Stop at once on a login wall, a checkpoint or an action block; never try to get around them.
// `strict` also reads the page text: only once the expected content is missing, since captions may
// quote anything.
async function gate(page, strict) {
  const state = await page.evaluate((strict) => {
    if (location.hostname !== "www.instagram.com") return "";
    const path = location.pathname;
    if (/^\/accounts\/(login|signup|emailsignup)/.test(path)) return "login";
    if (/^\/(challenge|accounts\/suspended|accounts\/disabled|auth_platform)/.test(path)) return "restriction";
    if (!/(^|;\s*)ds_user_id=/.test(document.cookie)) return "login";
    if (strict) {
      const text = document.body ? document.body.innerText.slice(0, 3000) : "";
      if (/请稍后重试|稍后再试|Try Again Later|我们限制了|We restrict certain activity|确认是你本人|Confirm it's you|账户已被停用|帐户已被停用|Your account has been (disabled|suspended)/i.test(text)) {
        return "restriction";
      }
    }
    return "";
  }, !!strict);
  if (state) throw stop(state);
}

async function searchPosts() {
  const [search] = await tabs(2);
  // Load more results only while the tab still shows this keyword (it may have been closed and replaced).
  const continuing = !input.navigate && await search.evaluate(() =>
    location.pathname.startsWith("/explore/search/keyword") ? new URLSearchParams(location.search).get("q") : null) === input.kw;
  if (!continuing) {
    await search.goto(HOME + "/explore/search/keyword/?q=" + encodeURIComponent(input.kw), { timeout: 45000 });
  } else {
    await gate(search);
    if (input.scroll) {
      await search.evaluate(() => {
        const links = document.querySelectorAll('main a[href*="/p/"], main a[href*="/reel/"]');
        if (links.length) links[links.length - 1].scrollIntoView({ block: "end" });
        window.scrollBy(0, Math.round(window.innerHeight / 2));
      });
    }
  }
  const deadline = Date.now() + 25000;
  while (true) {
    await delay(1500);
    await gate(search);
    const hits = await search.evaluate(() => [...document.querySelectorAll("main a[href]")].map((a) => {
      const match = (a.getAttribute("href") || "").match(/^\/(?:[^/]+\/)?(?:p|reel)\/([A-Za-z0-9_-]+)\/?$/);
      if (!match) return null;
      const video = a.querySelector("video");
      const label = (name) => a.querySelector(`svg[aria-label="${name}"]`);
      return {
        id: match[1],
        // A Reel's card plays the clip: this is the video saved with it.
        video: video ? video.getAttribute("src") || "" : "",
        kind: label("Reels") || label("Clip") || label("视频片段") ? "reel" : label("轮播") || label("Carousel") ? "carousel" : "",
      };
    }).filter(Boolean));
    if (hits.length) return hits;
    const empty = await search.evaluate(() => /未找到结果|没有找到|没有结果|找不到任何结果|No results/i.test((document.querySelector("main") || document.body).innerText));
    if (empty) return [];
    if (Date.now() >= deadline) {
      await gate(search, true);
      // Say what the page shows instead, so a restriction this script does not recognise is visible.
      const shown = await search.evaluate(() =>
        (location.pathname + " " + document.body.innerText).replace(/\s+/g, " ").trim().slice(0, 120));
      throw stop("search_timeout|" + shown);
    }
  }
}

// The post's own data, embedded as JSON in the page. Runs in the page; null while it is missing.
const readMedia = (code) => {
  const find = (value, depth) => {
    if (!value || typeof value !== "object" || depth > 60) return null;
    if (value.code === code && value.user && (value.image_versions2 || value.carousel_media)) return value;
    for (const child of Object.values(value)) {
      const found = find(child, depth + 1);
      if (found) return found;
    }
    return null;
  };
  let media = null;
  for (const script of document.querySelectorAll('script[type="application/json"]')) {
    const text = script.textContent;
    if (!text.includes("shortcode__web_info") || !text.includes(code)) continue;
    try { media = find(JSON.parse(text), 0); } catch { media = null; }
    if (media) break;
  }
  if (!media) return null;
  const best = (versions) => (versions && versions.candidates && versions.candidates[0] || {}).url || "";
  const items = media.carousel_media && media.carousel_media.length ? media.carousel_media : [media];
  const caption = media.caption && media.caption.text || "";
  const user = media.user;
  return {
    post_id: media.code,
    url: "https://www.instagram.com/p/" + media.code + "/",
    type: media.media_type === 8 ? "carousel" : media.media_type === 2 ? (media.product_type === "clips" ? "reel" : "video") : "image",
    product_type: media.product_type || "",
    caption,
    tags: [...new Set(caption.match(/#[^\s#]+/g) || [])],
    likes: typeof media.like_count === "number" ? media.like_count : null,
    likes_hidden: !!media.like_and_view_counts_disabled,
    comments_count: typeof media.comment_count === "number" ? media.comment_count : null,
    play_count: [media.play_count, media.ig_play_count, media.view_count].find((n) => typeof n === "number") ?? null,
    taken_at: media.taken_at || null,
    location: media.location && media.location.name || "",
    author: user.username || "",
    author_name: user.full_name || "",
    user_id: String(user.pk || user.id || ""),
    verified: user.is_verified ? "official" : "",
    profile_link: user.username ? "https://www.instagram.com/" + user.username + "/" : "",
    coauthors: (media.coauthor_producers || []).map((u) => u.username).filter(Boolean),
    image_count: media.carousel_media_count || items.length,
    // Every image of a carousel; a video's cover image.
    images: items.map((item) => ({ url: best(item.image_versions2), video: item.media_type === 2 })).filter((x) => x.url),
    accessibility_caption: media.accessibility_caption || "",
  };
};

async function readNote() {
  const [, page] = await tabs(2);
  await page.goto(input.url, { timeout: 45000 });
  const deadline = Date.now() + 12000;
  let note = null;
  while (true) {
    await delay(1500);
    await gate(page);
    note = await page.evaluate(readMedia, input.id);
    if (note || Date.now() >= deadline) break;
  }
  if (!note) {
    await gate(page, true);
    const gone = await page.evaluate(() =>
      /抱歉，此页面无法访问|此页面无法访问|Sorry, this page isn't available|Post isn't available|内容无法显示/i.test(document.body ? document.body.innerText : ""));
    throw Error(gone ? "NOTE_UNAVAILABLE" : "帖子页面 12 秒内没有加载出帖子数据");
  }
  return note;
}

// What screening needs from a profile page, from the user data the page itself loads.
async function readAuthor() {
  const [, page] = await tabs(2);
  const username = decodeURIComponent((String(input.url).match(/instagram\.com\/([^/?#]+)/) || [])[1] || "");
  const graphql = new Set(), finished = new Set(), checked = new Set();
  const find = (value, depth) => {
    if (!value || typeof value !== "object" || depth > 60) return null;
    if ("follower_count" in value && value.username === username) return value;
    for (const child of Object.values(value)) {
      const found = find(child, depth + 1);
      if (found) return found;
    }
    return null;
  };
  const parse = (body) => {
    for (const part of [body, ...body.split("\n")]) {
      try {
        const found = find(JSON.parse(part), 0);
        if (found) return found;
      } catch {
        // not JSON, or not this user
      }
    }
    return null;
  };
  await page.cdp("Network.enable", { maxResourceBufferSize: 20000000, maxTotalBufferSize: 50000000 });
  try {
    await page.events();
    await page.goto(input.url, { timeout: 45000 });
    const deadline = Date.now() + 15000;
    while (Date.now() < deadline) {
      await delay(1500);
      await gate(page);
      for (const event of await page.events()) {
        const id = event.params && event.params.requestId;
        if (event.method === "Network.responseReceived" && /graphql/.test(event.params.response.url || "")) graphql.add(id);
        if (event.method === "Network.loadingFinished") finished.add(id);
      }
      for (const id of graphql) {
        if (!finished.has(id) || checked.has(id)) continue;
        checked.add(id);
        let body = "";
        try {
          body = (await page.cdp("Network.getResponseBody", { requestId: id })).body || "";
        } catch {
          continue;
        }
        if (!body.includes('"follower_count"')) continue;
        const user = parse(body);
        if (!user) continue;
        return {
          user_id: String(user.pk || user.id || ""),
          username: user.username,
          followers: typeof user.follower_count === "number" ? user.follower_count : null,
          verified: user.is_verified ? "official" : "",
          // account_type 2 is a business account, 3 a creator account, 1 a personal one.
          business: user.is_business === true || Number(user.account_type) === 2,
          account_type: Number(user.account_type) || null,
          category: user.category || "",
          nickname: user.full_name || "",
          url: HOME + "/" + user.username + "/",
        };
      }
    }
    await gate(page, true);
    return null;
  } finally {
    try { await page.cdp("Network.disable"); } catch { /* the page may be gone */ }
  }
}

// The login space shows instagram.com; the console reads the login state from it.
async function loginState() {
  const [page] = await tabs(1);
  await page.goto(HOME + "/", { timeout: 45000 });
  await delay(3000);
  const state = await page.evaluate(() => {
    if (location.hostname !== "www.instagram.com") return "unknown";
    const path = location.pathname;
    if (/^\/(challenge|accounts\/suspended|accounts\/disabled|auth_platform)/.test(path)) return "verify";
    if (/(^|;\s*)ds_user_id=/.test(document.cookie)) return "ok";
    return "login";
  });
  // Leave the page to the user when they have to log in or verify there.
  if (state !== "ok") await task.handOff();
  return state;
}

// Opens the login page in the login space and gives the space to the user to log in.
async function loginOpen() {
  const [page] = await tabs(1);
  await page.goto(HOME + "/accounts/login/", { timeout: 45000 });
  await task.handOff();
  return true;
}

const OPS = { search: searchPosts, note: readNote, author: readAuthor, login: loginState, login_open: loginOpen };
