// Weibo (微博). Needs common.js before it and run.js after it (see common.js).
//
// Search result pages (s.weibo.com) are plain HTML holding whole posts; the collector saves the
// posts from there and never opens them. Only where a post was sent from is missing there; it is
// asked from weibo.com (readRegions). A profile page (weibo.com/u/<uid>) is a Vue app: its user
// data is read from the components, for follower counts.

const SEARCH = "https://s.weibo.com/weibo?q=";

// Stop at once on a login wall or a verification page; never try to get around them.
async function gate(page) {
  const state = await page.evaluate(() => {
    const host = location.hostname, path = location.pathname;
    if (/^(passport|login)\./.test(host) || /^\/(newlogin|signin|login)\b/.test(path)) return "login";
    if (/Sina Visitor System/i.test(document.title)) return "login";
    const config = window.$CONFIG;
    if (host === "s.weibo.com" && config && "islogin" in config && !["1", 1, true].includes(config.islogin)) return "login";
    // A restriction page is short; result and profile pages are long and may quote anything.
    const text = document.body ? document.body.innerText : "";
    if (text.length < 800 && /验证码|安全验证|请完成验证|访问频次|过于频繁|频繁访问|异常访问|账号存在异常|暂时无法访问|请稍后再试/.test(text)) {
      return "restriction";
    }
    return "";
  });
  if (state) throw stop(state);
}

// Everything a result page shows about its posts. Runs in the page; null while it is not ready.
const readResults = () => {
  const cards = [...document.querySelectorAll("div.card-wrap[mid]")];
  const pager = document.querySelector(".m-page2, .m-page");
  const main = document.querySelector("#pl_feedlist_index") || document.body;
  if (!cards.length) {
    // No results at all, or a page number past the last page.
    return /找到0条结果|抱歉，未找到|没有找到相关/.test(main.innerText) || pager ? { posts: [], last: true } : null;
  }
  const next = pager && pager.querySelector("a.next");
  const url = (value) => {
    try { return new URL(value, location.href); } catch { return null; }
  };
  const uidOf = (link) => {
    const address = link && url(link.getAttribute("href"));
    return address ? (address.pathname.match(/^\/(?:u\/)?(\d+)/) || [])[1] || "" : "";
  };
  // The text of a post as written: emoji as their names, line breaks kept, the 展开/收起 links dropped.
  const plain = (node) => {
    if (!node) return "";
    const copy = node.cloneNode(true);
    copy.querySelectorAll('a[action-type="fl_unfold"], a[action-type="fl_fold"], i.wbicon').forEach((e) => e.remove());
    copy.querySelectorAll("img").forEach((img) => img.replaceWith(img.getAttribute("alt") || img.getAttribute("title") || ""));
    copy.querySelectorAll("br").forEach((br) => br.replaceWith("\n"));
    return copy.textContent.replace(/​/g, "").split("\n").map((line) => line.trim()).join("\n")
      .replace(/\n{3,}/g, "\n\n").trim();
  };
  const topics = (node) => node
    ? [...new Set([...node.querySelectorAll("a")].map((a) => a.textContent.trim()).filter((t) => /^#.+#$/.test(t)))]
    : [];
  const textOf = (box) => box.querySelector(':scope > p[node-type="feed_list_content_full"], :scope [node-type="feed_list_content_full"]')
    || box.querySelector(':scope > p[node-type="feed_list_content"], :scope [node-type="feed_list_content"]');
  // Images at full size, and the video the card's player holds with its cover.
  const mediaOf = (media) => {
    if (!media) return { images: [], video: "", poster: "" };
    const list = media.querySelector('[node-type="fl_pic_list"]');
    const ids = ((list && list.getAttribute("action-data") || "").match(/(?:^|&)pic_ids=([^&]*)/) || [])[1] || "";
    const shown = [...(list ? list.querySelectorAll("li img") : [])].map((img) => img.getAttribute("src") || "");
    const large = (src) => src.replace(/^\/\//, "https://")
      .replace(/\/(orj\d+|thumb\d+|bmiddle|mw\d+|wap\d+|small|square|thumbnail|large|crop[^/]*)\//, "/large/");
    const images = ids
      ? ids.split(",").filter(Boolean).map((id) => {
        const src = shown.find((s) => s.includes(id));
        return src ? large(src) : "https://wx1.sinaimg.cn/large/" + id + ".jpg";
      })
      : shown.filter(Boolean).map(large);
    // The video card's player. A Live Photo in the picture list counts as an image: its clip is not
    // the post's video, and only the still is kept.
    const player = [...media.querySelectorAll("[data-str]")].find((e) => !(list && list.contains(e)));
    const data = player ? player.getAttribute("data-str") || "" : "";
    return {
      images,
      video: (data.match(/src:\s*'([^']+)'/) || [])[1] || "",
      poster: (data.match(/poster:\s*'([^']+)'/) || [])[1] || "",
    };
  };
  const original = (box) => {
    const name = box.querySelector("a.name");
    const body = textOf(box);
    const link = [...box.querySelectorAll(".func a[href]")].map((a) => url(a.getAttribute("href")))
      .find((u) => u && /(^|\.)weibo\.com$/.test(u.hostname) && u.pathname.split("/").filter(Boolean).length === 2);
    const mid = ((box.querySelector('[action-data*="mid="]') || { getAttribute: () => "" }).getAttribute("action-data")
      .match(/(?:^|&)mid=(\d+)/) || [])[1] || "";
    return {
      author: (name ? name.getAttribute("nick-name") || name.textContent : "").replace(/^@/, "").trim(),
      user_id: uidOf(name), text: plain(body), url: link ? "https://weibo.com" + link.pathname : "",
      mid, deleted: !body, ...mediaOf(box.querySelector('[node-type="feed_list_media_prev"]')),
    };
  };
  const posts = cards.map((card) => {
    const content = card.querySelector(".card-feed > .content");
    if (!content) return null;
    const name = content.querySelector(":scope > .info a.name");
    const from = content.querySelector(":scope > .from");
    const link = from && from.querySelector("a");
    const address = link && url(link.getAttribute("href"));
    const [uid, bid] = address ? address.pathname.split("/").filter(Boolean) : [];
    const userId = uidOf(name);
    const badge = card.querySelector(".avator .woo-avatar-icon");
    const use = badge && badge.querySelector("use");
    const icon = (use ? use.getAttribute("xlink:href") || use.getAttribute("href") || "" : "").replace(/^#/, "");
    const full = content.querySelector(':scope > p[node-type="feed_list_content_full"]');
    const body = full || content.querySelector(':scope > p[node-type="feed_list_content"]');
    const repost = content.querySelector(":scope > .card-comment");
    const acts = [...card.querySelectorAll(".card > .card-act li")].map((li) => li.innerText.trim());
    return {
      id: card.getAttribute("mid"),
      bid: bid || "",
      url: uid && bid ? "https://weibo.com/" + uid + "/" + bid : "",
      user_id: userId,
      author: name ? name.getAttribute("nick-name") || name.textContent.trim() : "",
      profile: userId ? "https://weibo.com/u/" + userId : "",
      // Blue V: organisations (企业、媒体、政府…); gold, orange and yellow V: verified people.
      verified: !badge ? "" : icon === "woo_svg_vblue" ? "enterprise"
        : /^woo_svg_v(gold|orange|yellow)$/.test(icon) ? "official" : "unknown",
      verified_label: badge ? badge.getAttribute("title") || "" : "",
      text: plain(body),
      tags: topics(body),
      long: !!full,
      date_display: (link ? link.textContent : "").replace(/\s*转赞人数超过.*$/, "").trim(),
      source: [...(from ? from.querySelectorAll("a") : [])].slice(1).map((a) => a.textContent.trim()).filter(Boolean).join(" "),
      reposts: acts[0] || "", comments: acts[1] || "", likes: acts[2] || "",
      ...mediaOf(content.querySelector(':scope > [node-type="feed_list_media_prev"]')),
      repost: repost ? original(repost) : null,
    };
  }).filter(Boolean);
  return { posts, last: !next || next.classList.contains("disabled") };
};

// One result page: { posts, last }. `last` is true on the last page there is.
async function searchPage() {
  const [search] = await tabs(2);
  const number = Math.max(1, Number(input.page) || 1);
  await search.goto(SEARCH + encodeURIComponent(input.kw) + (number > 1 ? "&page=" + number : ""), { timeout: 30000 });
  const deadline = Date.now() + 20000;
  while (true) {
    await delay(1000);
    await gate(search);
    const result = await search.evaluate(readResults);
    if (result) return result;
    if (Date.now() >= deadline) {
      // Say what the page shows instead, so a restriction this script does not recognise is visible.
      const shown = await search.evaluate(() =>
        (location.pathname + " " + document.body.innerText).replace(/\s+/g, " ").trim().slice(0, 120));
      throw stop("search_timeout|" + shown);
    }
  }
}

// Where each post was sent from (IP属地): { regions: { bid: "发布于 四川" }, error }. Result cards
// do not show it. A post page reads it from weibo.com/ajax/statuses/show, which answers requests
// made from a weibo.com page only (from s.weibo.com, or with the API address opened as a page, it
// refuses them). So the second tab goes to the first post's own page, unless it already shows a
// weibo.com page, and asks there for one post after another. A post that is gone is left out;
// any other failure ends the round, and the posts not asked yet are left out.
async function readRegions() {
  const [, page] = await tabs(2);
  const posts = (Array.isArray(input.posts) ? input.posts : []).filter((post) => post
    && /^[0-9A-Za-z]{5,16}$/.test(String(post.bid)) && /^https:\/\/weibo\.com\/\d+\//.test(String(post.url)));
  const regions = {};
  if (!posts.length) return { regions, error: "" };
  let ready = false;
  try {
    ready = await page.evaluate(() => location.hostname === "weibo.com" && document.contentType === "text/html"
      && !location.pathname.startsWith("/ajax/"));
  } catch {
    // The tab is still loading or blank; open the post page below.
  }
  if (!ready) {
    await page.goto(posts[0].url, { timeout: 30000 });
    await delay(2500);
  }
  await gate(page);
  let error = "";
  for (const [index, post] of posts.entries()) {
    if (index) await delay(600 + Math.random() * 800);
    const answer = await page.evaluate(async (bid) => {
      try {
        const token = (document.cookie.match(/(?:^|;\s*)XSRF-TOKEN=([^;]+)/) || [])[1];
        const headers = { accept: "application/json, text/plain, */*", "x-requested-with": "XMLHttpRequest" };
        if (token) headers["x-xsrf-token"] = decodeURIComponent(token);
        const response = await fetch("/ajax/statuses/show?id=" + encodeURIComponent(bid) + "&locale=zh-CN", { headers });
        if (!response.ok) return { status: response.status };
        const data = await response.json();
        if (data && (data.idstr || data.mid)) return { region: typeof data.region_name === "string" ? data.region_name : "" };
        return { ok: data ? data.ok : null };
      } catch (e) {
        return { error: String((e && e.message) || e).slice(0, 80) };
      }
    }, post.bid);
    if ("region" in answer) {
      regions[post.bid] = answer.region;
      continue;
    }
    // Weibo answers -100 when the login is gone, and 414 (or 418, 429) when it asks too often.
    if (answer.ok === -100) throw stop("login");
    if ([414, 418, 429].includes(answer.status)) throw stop("restriction");
    if (answer.status || answer.error) {
      error = answer.error || "HTTP " + answer.status;
      break;
    }
  }
  return { regions, error };
}

// What screening needs from a profile page: follower count and verification.
async function readAuthor() {
  const [, page] = await tabs(2);
  const uid = (String(input.url).match(/\/u\/(\d+)/) || [])[1] || "";
  await page.goto(input.url, { timeout: 30000 });
  const deadline = Date.now() + 15000;
  while (true) {
    await delay(1500);
    await gate(page);
    const user = await page.evaluate((uid) => {
      const root = document.querySelector("#app");
      if (!root || !root._vnode) return null;
      const seen = new Set();
      let found = null;
      const walk = (vnode) => {
        if (found || !vnode || typeof vnode !== "object" || seen.has(vnode) || seen.size > 60000) return;
        seen.add(vnode);
        const component = vnode.component;
        if (component) {
          const user = component.props && component.props.user;
          if (user && typeof user === "object" && String(user.idstr || user.id) === uid && "followers_count" in user) {
            found = user;
            return;
          }
          walk(component.subTree);
        }
        if (Array.isArray(vnode.children)) vnode.children.forEach(walk);
        if (vnode.suspense) walk(vnode.suspense.activeBranch);
      };
      walk(root._vnode);
      if (!found) return null;
      const type = Number(found.verified_type);
      return {
        user_id: String(found.idstr || found.id),
        // verified_type 0: a verified person (yellow, orange or gold V); 1-7: an organisation (blue V).
        verified: !found.verified ? "" : type === 0 ? "official" : type >= 1 && type <= 7 ? "enterprise" : "unknown",
        verified_type: type,
        verified_reason: found.verified_reason || "",
        followers: typeof found.followers_count === "number" ? found.followers_count : null,
        followers_display: String(found.followers_count_str || found.followers_count || ""),
        nickname: found.screen_name || "",
        bio: found.description || "",
        location: found.location || "",
        ip_location: (document.body.innerText.match(/IP属地[：:]\s*(\S+)/) || [])[1] || "",
        url: "https://weibo.com/u/" + String(found.idstr || found.id),
      };
    }, uid);
    if (user) return user;
    if (Date.now() >= deadline) return null;
  }
}

// The login space shows weibo.com; the console reads the login state from it.
async function loginState() {
  const [page] = await tabs(1);
  await page.goto("https://weibo.com/", { timeout: 30000 });
  await delay(3000);
  const state = await page.evaluate(() => {
    const host = location.hostname, path = location.pathname;
    const text = document.body ? document.body.innerText : "";
    if (text.length < 800 && /验证码|安全验证|请完成验证/.test(text)) return "verify";
    if (/^(passport|login)\./.test(host) || /^\/(newlogin|signin|login)\b/.test(path)) return "login";
    if (window.$CONFIG && window.$CONFIG.user && window.$CONFIG.user.idstr) return "ok";
    if (/Sina Visitor System/i.test(document.title)) return "login";
    const visible = (e) => e && e.getClientRects().length;
    if ([...document.querySelectorAll("a,button")].some((e) => visible(e) && /^(登录|立即登录)$/.test(e.innerText.trim()))) return "login";
    return "unknown";
  });
  // Leave the page to the user when they have to log in or verify there.
  if (state !== "ok") await task.handOff();
  return state;
}

// Opens weibo.com in the login space and gives the space to the user to log in.
async function loginOpen() {
  const [page] = await tabs(1);
  await page.goto("https://weibo.com/", { timeout: 30000 });
  await task.handOff();
  return true;
}

const OPS = {
  search: searchPage, regions: readRegions, author: readAuthor, login: loginState, login_open: loginOpen,
};
