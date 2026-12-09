// Runs inside `ego-browser nodejs` (ego lite). Python prepends `const input = {...};`
// and reads the single `XHS_RESULT:<base64 JSON>` line printed at the end.
// Stop markers are built by concatenation so they never appear verbatim in echoed source.
const SPACE = input.space || "小红书采集";
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const stop = (reason) => Error("XHS_STOP_" + reason);
let task = null;

async function spaceState() {
  const entry = (await listTaskSpaces()).find((s) => s.name === SPACE);
  return entry ? { id: entry.id, ownership: entry.ownership } : null;
}

// ego lite records who controls each task space. Work in ours only while ego lists it as the
// Agent's. Take it back from the user only on a request the user made in the console: `resume`
// for a space we handed off (login, verification), `claim` once the user agreed to give back a
// space they took over themselves.
async function openSpace() {
  const entry = await spaceState();
  if (!entry) return await taskSpace(SPACE);
  if (entry.ownership === "agent") return await taskSpace(entry.id);
  if (entry.ownership === "agentDelegatedToUser") {
    if (input.resume) return await takeOverTaskSpace(entry.id);
    throw stop("handed_off");
  }
  if (input.claim) return await claimTaskSpace(entry.id);
  throw stop("user_owned");
}

// ego lite names new tabs itself (p1, p2, ...), so newPage() cannot be asked for a given name:
// looking for a fixed name and calling newPage() when it is missing opens one more tab on every
// call once that tab was closed, until ego lite refuses to open more. Use the lowest-numbered
// tabs instead and close the rest. In the collector space the first shows search results, the
// second notes and author pages. After a claim no tab has a name yet: adopt the tabs the
// collector opened earlier, never the user's own, and leave the user's tabs open.
async function tabs(count) {
  const number = (label) => Number(String(label).replace(/\D/g, "")) || 0;
  const managed = async () => (await task.pages()).sort((a, b) => number(a.label) - number(b.label));
  let pages = await managed();
  if (pages.length < count) {
    const ours = (await task.tabs()).filter((t) => !t.label && t.openedBy === "agent");
    for (const t of ours.slice(0, count - pages.length)) await task.adopt(t.page);
    for (let i = (await managed()).length; i < count; i++) await task.newPage();
    pages = await managed();
    if (pages.length < count) throw Error("ego lite did not open the tabs the collector needs");
  }
  for (const page of pages.slice(count)) {
    try {
      await (page.openedBy === "agent" ? page.close() : task.release(page.label));
    } catch {
      // A tab that cannot be closed or released only costs one slot; keep going.
    }
  }
  return pages.slice(0, count);
}

// Stop at once on a login wall or a verification page; never try to get around them.
async function gate(page) {
  const state = await page.evaluate(() => {
    // Xiaohongshu sends blocked visitors to /website-login/captcha or /website-login/error.
    if (/^\/website-login\/(captcha|error)/.test(location.pathname)) return "restriction";
    const text = document.body ? document.body.innerText : "";
    if (/登录后查看|登录后浏览|手机号登录/.test(text)) return "login";
    if (/安全验证|访问频繁|访问受限|安全限制|请完成验证|访问异常|操作过于频繁|请求过于频繁|频次异常|请勿频繁操作|IP存在风险|切换可靠网络/.test(text)) {
      return "restriction";
    }
    return "";
  });
  if (state) throw stop(state);
}

// A tab may still show the login wall from an earlier session; check pages only after loading them.
async function searchNotes() {
  const [search] = await tabs(2);
  // Load more results only while the tab still shows this keyword (it may have been closed and replaced).
  const continuing = !input.navigate && await search.evaluate(() =>
    location.pathname === "/search_result" ? new URLSearchParams(location.search).get("keyword") : null) === input.kw;
  if (!continuing) {
    await search.goto("https://www.xiaohongshu.com/search_result?keyword=" + encodeURIComponent(input.kw));
  } else {
    await gate(search);
    if (input.scroll) {
      await search.evaluate(() => {
        const cards = document.querySelectorAll("section.note-item");
        if (cards.length) cards[cards.length - 1].scrollIntoView({ block: "end" });
      });
    }
  }
  const deadline = Date.now() + 20000;
  while (true) {
    await delay(1000);
    await gate(search);
    // Each card also links to its author's profile; the collector screens authors with it.
    const hits = await search.evaluate(() =>
      [...document.querySelectorAll("section.note-item")].map((card) => {
        const cover = card.querySelector("a.cover");
        const author = card.querySelector('a.author[href*="/user/profile/"]') || card.querySelector('a[href*="/user/profile/"]');
        return {
          id: cover ? cover.pathname.split("/").pop() : "",
          url: cover ? cover.href : "",
          user_id: author ? author.pathname.split("/").pop() : "",
          profile: author ? author.href : "",
          author: author?.querySelector(".name")?.innerText.trim() || "",
        };
      }).filter((x) => /^[0-9a-f]{24}$/.test(x.id)));
    if (hits.length) return hits;
    const empty = await search.evaluate(() => /暂无搜索结果|没有找到相关笔记/.test(document.body.innerText));
    if (empty) return [];
    if (Date.now() >= deadline) {
      // Say what the page shows instead, so a restriction this script does not recognise is visible.
      const shown = await search.evaluate(() =>
        (location.pathname + " " + document.body.innerText).replace(/\s+/g, " ").trim().slice(0, 120));
      throw stop("search_timeout|" + shown);
    }
  }
}

async function readNote() {
  const [, page] = await tabs(2);
  await page.goto(input.url);
  await delay(2100);
  await gate(page);
  const note = await page.evaluate(() => {
    const root = document.querySelector(".note-container");
    if (!root) return null;
    const text = (selector) => root.querySelector(selector)?.innerText?.trim() || "";
    // With zero likes/comments the page shows the label ("赞", "评论") instead of a number.
    const count = (selector) => { const value = text(selector); return /\d/.test(value) ? value : value ? "0" : ""; };
    const author = root.querySelector('.author-wrapper a[href*="/user/profile/"]');
    const slides = [...root.querySelectorAll(".swiper-slide:not(.swiper-slide-duplicate)")];
    const images = slides
      .map((s) => ({ index: Number(s.dataset.swiperSlideIndex), url: s.querySelector("img")?.src || "" }))
      .sort((a, b) => a.index - b.index);
    const video = root.querySelector("video");
    const fraction = root.querySelector(".fraction")?.innerText || "";
    if (video && !images.length && video.poster) images.push({ index: 0, url: video.poster });
    const total = document.querySelector(".comments-container .total")?.innerText.match(/[\d,]+/)?.[0] || "";
    return {
      note_id: location.pathname.split("/").pop(),
      title: text("#detail-title"),
      desc: text("#detail-desc"),
      type: video ? "video" : "normal",
      user_id: author?.pathname.split("/").pop(),
      profile_link: author?.href,
      author: text(".author-wrapper .username"),
      date_display: text(".date"),
      tags: [...root.querySelectorAll("#detail-desc a")].map((a) => a.innerText.trim()).filter((t) => t.startsWith("#")),
      likes: count(".engage-bar .like-wrapper .count"),
      collects: count(".engage-bar .collect-wrapper .count"),
      comments_display: count(".engage-bar .chat-wrapper .count") || total,
      image_count: Number(fraction.split("/")[1]) || images.length,
      images,
    };
  });
  if (!note || note.note_id !== input.id || !note.user_id || !(note.title || note.desc)) {
    throw Error("NOTE_UNAVAILABLE");
  }
  return note;
}

// Reads the comments of the note open in the second tab (call readNote first).
async function readComments() {
  const [, page] = await tabs(2);
  const limit = Math.max(1, Math.min(200, Number(input.limit) || 50));
  const deadline = Date.now() + (Number(input.deadline_ms) || 60000);
  const seen = new Map();
  let total = null, warning = null, lastSize = -1, stalled = 0;
  try {
    while (Date.now() < deadline) {
      await gate(page);
      const state = await page.evaluate(({ id, limit }) => {
        if (location.pathname.split("/").pop() !== id) throw Error("note changed");
        const root = document.querySelector(".comments-container");
        const empty = document.querySelector(".note-container .comments-el .no-comments");
        if (empty?.getClientRects().length && /这是一片荒地|暂无评论|还没有评论/.test(empty.innerText)
            && !document.querySelector(".note-container .comment-item")) {
          return { rows: [], total: 0, end: true };
        }
        if (!root) return { rows: [], total: null };
        const rows = [...root.querySelectorAll(".comment-item")].slice(0, limit).map((el) => {
          const body = el.querySelector(".content")?.cloneNode(true);
          for (const im of body?.querySelectorAll("img") || []) im.replaceWith(document.createTextNode(im.alt || "[表情]"));
          const author = el.querySelector(".author .name");
          return {
            comment_id: el.id.replace("comment-", ""),
            thread_id: el.closest(".parent-comment")?.querySelector(".comment-item")?.id.replace("comment-", ""),
            is_reply: el.classList.contains("comment-item-sub"),
            author: author?.innerText,
            user_id: author?.pathname.split("/").pop(),
            text: body?.textContent.trim() || "",
            date_display: el.querySelector(".date")?.innerText,
            likes_display: el.querySelector(".like .count")?.innerText,
            image_urls: [...el.querySelectorAll(".comment-picture img")].map((i) => i.currentSrc || i.src),
            emoji_urls: [...el.querySelectorAll(".content img")].map((i) => i.src),
          };
        });
        const value = root.querySelector(".total")?.innerText.match(/[\d,]+/)?.[0];
        return {
          rows,
          total: value ? Number(value.replaceAll(",", "")) : null,
          more: [...root.querySelectorAll(".show-more")].some((e) => e.innerText.includes("展开")),
          end: /THE END/i.test(root.innerText),
        };
      }, { id: input.id, limit });
      if (state.total != null) total = state.total;
      for (const row of state.rows) if (row.comment_id && seen.size < limit) seen.set(row.comment_id, row);
      if (seen.size >= limit || (total !== null && seen.size === total)) break;
      if (state.end && !state.more) break;
      stalled = lastSize === seen.size ? stalled + 1 : 0;
      lastSize = seen.size;
      if (stalled >= 3) break;
      if (state.more) {
        await page.click('css=.comments-container .show-more:has-text("展开") >> nth=0', { label: "展开公开评论回复" });
      } else {
        await page.evaluate(() => {
          const root = document.querySelector(".comments-container");
          const items = root?.querySelectorAll(".comment-item");
          (items?.length ? items[items.length - 1] : root)?.scrollIntoView({ block: "end" });
        });
      }
      await delay(1800);
    }
  } catch (error) {
    if (String(error).includes("XHS_STOP_")) throw error;
    warning = "comment_read_error";
  }
  return { comment_items: [...seen.values()], comments_page_total: total, comment_warning: warning };
}

async function readAuthor() {
  const [, page] = await tabs(2);
  await page.goto(input.url);
  await delay(1800);
  await gate(page);
  return await page.evaluate(() => {
    const root = document.querySelector(".user-info");
    if (!root) return null;
    const text = (selector) => root.querySelector(selector)?.innerText.trim() || "";
    // A verified account has a badge after its name: the blue "company" icon for enterprises and
    // organisations, the red "famous" one for officially verified people. The page state has the
    // same as verifyInfo.redOfficialVerifyType: 1 red, 2 blue.
    const badge = root.querySelector(".verify-icon");
    const use = badge?.querySelector("use");
    const icon = (use?.getAttribute("href") || use?.getAttribute("xlink:href") || "").split("#").pop();
    const data = window.__INITIAL_STATE__?.user?.userPageData;
    const type = Number((data?.value ?? data)?.verifyInfo?.redOfficialVerifyType) || 0;
    const verified = { company: "enterprise", famous: "official" }[icon]
      || (type === 1 ? "official" : type > 1 ? "enterprise" : badge ? "unknown" : "");
    return {
      user_id: location.pathname.split("/").pop(),
      verified,
      url: location.origin + location.pathname,
      nickname: text(".user-name"),
      red_id: text(".user-redId").replace(/^小红书号[：:]\s*/, ""),
      ip_location: text(".user-IP").replace(/^IP属地[：:]\s*/, ""),
      bio: text(".user-desc"),
      counts: Object.fromEntries([...root.querySelectorAll(".user-interactions .count")]
        .map((e) => [e.nextElementSibling?.innerText || "", e.innerText])),
      avatar_url: root.querySelector("img.user-image")?.src,
    };
  });
}

// The login space shows the explore page; the console reads the login state from it.
async function loginState() {
  const [page] = await tabs(1);
  await page.goto("https://www.xiaohongshu.com/explore");
  await delay(1500);
  const state = await page.evaluate(() => {
    if (location.hostname !== "www.xiaohongshu.com") return "unknown";
    if (/^\/website-login\/(captcha|error)/.test(location.pathname)) return "verify";
    const text = document.body.innerText;
    const visible = (e) => e && e.getClientRects().length;
    if (/安全验证|请完成验证/.test(text)) return "verify";
    if (/手机号登录|扫码登录|登录后查看/.test(text)) return "login";
    if ([...document.querySelectorAll('a[href*="/user/profile/"]')].some((e) => visible(e) && e.innerText.trim() === "我")) return "ok";
    if ([...document.querySelectorAll("button,a")].some((e) => visible(e) && e.innerText.trim() === "登录")) return "login";
    return "unknown";
  });
  // Leave the page to the user when they have to log in or verify there.
  if (state !== "ok") await task.handOff();
  return state;
}

// Opens the explore page in the login space and gives the space to the user to log in.
async function loginOpen() {
  const [page] = await tabs(1);
  await page.goto("https://www.xiaohongshu.com/explore");
  await task.handOff();
  return true;
}

async function handOff() {
  await task.handOff();
  return true;
}

const operations = {
  search: searchNotes, note: readNote, comments: readComments, author: readAuthor,
  login: loginState, login_open: loginOpen, handoff: handOff, space: spaceState,
};
if (!operations[input.op]) throw Error("unknown operation: " + input.op);
if (input.op !== "space") task = await openSpace();
const result = await operations[input.op]();
console.log("XHS_RESULT:" + Buffer.from(JSON.stringify(result ?? null)).toString("base64"));
