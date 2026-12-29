// Xiaohongshu (小红书). Needs common.js before it and run.js after it (see common.js).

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

// Lists the notes on an author's profile page (its first tab, 笔记) in the first tab of the space.
// Without `navigate` the page already open is scrolled for the next batch of about 30.
async function authorNotes() {
  const [page] = await tabs(2);
  // The page's own data holds every note loaded so far and whether more follow; the cards cover
  // for it should its shape change. Other people's notes the page may recommend are left out.
  const read = () => page.evaluate((uid) => {
    const plain = (x) => x?.value ?? x;
    const user = window.__INITIAL_STATE__?.user;
    const shown = plain(user?.currentPageUserId);
    const own = !shown || shown === uid;
    const found = new Map();
    const add = (id, token, author) => {
      if (!/^[0-9a-f]{24}$/.test(id || "") || !token || found.has(id)) return;
      found.set(id, {
        id,
        url: "https://www.xiaohongshu.com/explore/" + id + "?xsec_token=" + encodeURIComponent(token) + "&xsec_source=pc_user",
        user_id: uid,
        profile: "https://www.xiaohongshu.com/user/profile/" + uid,
        author: author || "",
      });
    };
    const list = own ? plain(plain(user?.notes)?.[0]) : null;
    for (const item of Array.isArray(list) ? list : []) {
      const card = item?.noteCard;
      add(item?.id || card?.noteId, item?.xsecToken || card?.xsecToken, card?.user?.nickname || card?.user?.nickName);
    }
    for (const card of document.querySelectorAll("section.note-item")) {
      const cover = card.querySelector("a.cover");
      const author = card.querySelector('a.author[href*="/user/profile/"]');
      if (!cover || (author && author.pathname.split("/").pop() !== uid)) continue;
      add(cover.pathname.split("/").pop(), new URLSearchParams(cover.search).get("xsec_token"),
        author?.querySelector(".name")?.innerText.trim());
    }
    const query = own ? plain(plain(user?.noteQueries)?.[0]) : null;
    return {
      notes: [...found.values()],
      more: typeof query?.hasMore === "boolean" ? query.hasMore : null,
      empty: /还没有发布任何内容/.test(document.body.innerText),
    };
  }, input.uid);

  const continuing = !input.navigate && await page.evaluate((uid) =>
    location.pathname.startsWith("/user/profile/") && location.pathname.split("/").pop() === uid, input.uid);
  let before = 0;
  if (!continuing) {
    await page.goto(input.url);
  } else {
    await gate(page);
    before = (await read()).notes.length;
    // The page loads more on a scroll event, which needs some way to go: up a little, then down.
    await page.evaluate(() => window.scrollBy(0, -400));
    await delay(400);
    await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
  }
  const deadline = Date.now() + (continuing ? 8000 : 20000);
  while (true) {
    await delay(1000);
    await gate(page);
    const state = await read();
    const late = Date.now() >= deadline;
    if (continuing ? state.notes.length > before || state.more === false || late : state.notes.length || state.empty) {
      return { notes: state.notes, more: state.more, author: continuing ? null : await profileInfo(page) };
    }
    if (late) {
      const shown = await page.evaluate(() =>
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
    const id = location.pathname.split("/").pop();
    const slides = [...root.querySelectorAll(".swiper-slide:not(.swiper-slide-duplicate)")];
    // A Live Photo (实况图) slide also holds a short clip; it counts as an image, and only its
    // still picture (the slide's img) is kept.
    const images = slides
      .map((s) => ({ index: Number(s.dataset.swiperSlideIndex), url: s.querySelector("img")?.src || "" }))
      .sort((a, b) => a.index - b.index);
    // The page's own data says whether this is a video note; without it, a player outside the
    // image slides does.
    const map = window.__INITIAL_STATE__?.note?.noteDetailMap;
    const entry = (map?.value ?? map)?.[id];
    const data = (entry?.value ?? entry)?.note;
    const videos = [...root.querySelectorAll("video")];
    const player = videos.find((v) => !v.closest(".swiper-slide")) || (data?.type === "video" ? videos[0] : undefined);
    const isVideo = typeof data?.type === "string" ? data.type === "video" : !!player;
    // The clip the player plays: its own address, or (when it streams from a blob:) the one the
    // page data gives it, H.264 first because every video app opens it.
    const own = player ? player.currentSrc || player.src || "" : "";
    const stream = data?.video?.media?.stream || {};
    const listed = ["h264", "h265", "av1", "h266"]
      .flatMap((codec) => (Array.isArray(stream[codec]) ? stream[codec] : []))
      .flatMap((s) => [s?.masterUrl, ...(Array.isArray(s?.backupUrls) ? s.backupUrls : [])])
      .find((url) => typeof url === "string" && /^(https?:)?\/\//.test(url)) || "";
    // Where the note was sent from (IP属地). The page data has it only for notes from about the
    // last 30 days, and the date line then ends with it ("编辑于 2天前 四川"); older notes have none.
    const date = text(".date");
    const last = date.split(/\s+/).pop() || "";
    const place = typeof data?.ipLocation === "string" ? data.ipLocation
      : !data && /\s/.test(date) && !/\d|前|昨天|今天|刚刚|编辑于/.test(last) ? last : "";
    const fraction = root.querySelector(".fraction")?.innerText || "";
    if (isVideo && !images.length && player?.poster) images.push({ index: 0, url: player.poster });
    const total = document.querySelector(".comments-container .total")?.innerText.match(/[\d,]+/)?.[0] || "";
    return {
      note_id: id,
      title: text("#detail-title"),
      desc: text("#detail-desc"),
      type: isVideo ? "video" : "normal",
      video_url: !isVideo ? "" : /^https?:\/\//.test(own) ? own : listed,
      user_id: author?.pathname.split("/").pop(),
      profile_link: author?.href,
      author: text(".author-wrapper .username"),
      date_display: date,
      ip_location: place,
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
  return await profileInfo(page);
}

// What the profile page open in `page` says about its author.
async function profileInfo(page) {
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

const OPS = {
  search: searchNotes, note: readNote, comments: readComments, author: readAuthor, author_notes: authorNotes,
  login: loginState, login_open: loginOpen,
};
