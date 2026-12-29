const NATIVE_HOST = "com.napi_py.browser";
const NAPIPROJEKT_URL = "https://www.napiprojekt.pl/";
const CATALOG_PAGE_PATH_PREFIX = "/napisy1,7,0-dla-";
let nativePort = null;
let activeTabId = null;
let activeBridgeUrl = null;
let activeBridgeToken = null;

async function waitForTabComplete(tabId) {
  const currentTab = await chrome.tabs.get(tabId);
  if (currentTab.status === "complete") {
    return;
  }
  await new Promise((resolve, reject) => {
    let timer;
    const finish = () => {
      clearTimeout(timer);
      chrome.tabs.onUpdated.removeListener(listener);
      resolve();
    };
    const listener = (updatedTabId, changeInfo) => {
      if (updatedTabId === tabId && changeInfo.status === "complete") {
        finish();
      }
    };
    timer = setTimeout(() => {
      chrome.tabs.onUpdated.removeListener(listener);
      reject(new Error("Timed out waiting for the Napiprojekt tab to load"));
    }, 60000);
    chrome.tabs.onUpdated.addListener(listener);
    chrome.tabs.get(tabId).then((tab) => {
      if (tab.status === "complete") {
        finish();
      }
    }).catch(reject);
  });
}

function sendResult(result) {
  if (nativePort) {
    nativePort.postMessage({ type: "result", result });
  }
}

function isNapiprojektUrl(value) {
  try {
    const url = new URL(value);
    return url.protocol === "https:" && ["napiprojekt.pl", "www.napiprojekt.pl"].includes(url.hostname);
  } catch {
    return false;
  }
}

async function getNapiprojektTab() {
  const tabs = await chrome.tabs.query({ url: "https://www.napiprojekt.pl/*" });
  let tab = tabs.find((candidate) => candidate.id === activeTabId) || tabs[0];
  if (!tab) {
    tab = await chrome.tabs.create({ url: NAPIPROJEKT_URL, active: true });
  } else {
    await chrome.tabs.update(tab.id, { active: true });
    if (!tab.url || !tab.url.startsWith("https://www.napiprojekt.pl/")) {
      tab = await chrome.tabs.update(tab.id, { url: NAPIPROJEKT_URL });
    }
  }
  activeTabId = tab.id;
  if (tab.status !== "complete") {
    await waitForTabComplete(activeTabId);
  }
  return activeTabId;
}

async function openCatalogPage(tabId, pageUrl) {
  const expected = new URL(pageUrl);
  const tab = await chrome.tabs.get(tabId);
  const current = tab.url ? new URL(tab.url) : null;
  if (
    !current ||
    current.origin !== expected.origin ||
    !sameCatalogPagePath(current.pathname, expected.pathname, CATALOG_PAGE_PATH_PREFIX) ||
    current.search !== expected.search
  ) {
    await chrome.tabs.update(tabId, { url: expected.href });
    await waitForTabComplete(tabId);
  }
}

function normalizePathname(pathname) {
  try {
    return decodeURIComponent(pathname)
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "")
      .replace(/\/+$/, "")
      .toLocaleLowerCase() || "/";
  } catch {
    return pathname.replace(/\/+$/, "").toLocaleLowerCase() || "/";
  }
}

function sameCatalogPagePath(left, right, prefix) {
  const normalizedLeft = normalizePathname(left);
  const normalizedRight = normalizePathname(right);
  if (normalizedLeft === normalizedRight) {
    return true;
  }
  const normalizedPrefix = normalizePathname(prefix);
  const pageKey = (pathname) => {
    if (!pathname.startsWith(normalizedPrefix)) {
      return null;
    }
    const suffix = pathname.slice(normalizedPrefix.length);
    const id = suffix.match(/^(\d+)-/);
    if (!id) {
      return null;
    }
    const episode = suffix.match(/-s\d{2}e\d{2}$/);
    return id[1] + (episode ? episode[0] : "");
  };
  const leftKey = pageKey(normalizedLeft);
  return leftKey !== null && leftKey === pageKey(normalizedRight);
}

async function runJob(job) {
  if (job.action === "shutdown") {
    if (nativePort) {
      nativePort.postMessage({ type: "shutdown_ack" });
      nativePort.disconnect();
      nativePort = null;
    }
    return;
  }
  const tabId = await getNapiprojektTab();
  if (typeof job.resume_page_url === "string" && isNapiprojektUrl(job.resume_page_url)) {
    await openCatalogPage(tabId, job.resume_page_url);
  }
  const execution = await chrome.scripting.executeScript({
    target: { tabId },
    world: "MAIN",
    func: searchInPage,
    args: [job]
  });
  sendResult(
    execution[0].result || { request_id: job.request_id, status: "error", message: "No browser response" }
  );
}

async function searchInPage(job) {
  const looksLikeChallenge = (text) => {
    const documentContent = new DOMParser().parseFromString(text, "text/html");
    documentContent.querySelectorAll("script, style, noscript").forEach((element) => element.remove());
    const normalized = (documentContent.body?.innerText || documentContent.body?.textContent || text)
      .toLowerCase()
      .replace(/\s+/g, " ");
    return ["captcha", "verify you are human", "checking your browser", "security check"].some((part) =>
      normalized.includes(part)
    );
  };
  const fetchText = async (url, options) => {
    const response = await fetch(url, { credentials: "same-origin", ...options });
    return { status: response.status, text: await response.text() };
  };
  const normalizedPath = (pathname) => {
    try {
      return decodeURIComponent(pathname)
        .normalize("NFD")
        .replace(/[\u0300-\u036f]/g, "")
        .replace(/\/+$/, "")
        .toLocaleLowerCase() || "/";
    } catch {
      return pathname.replace(/\/+$/, "").toLocaleLowerCase() || "/";
    }
  };
  const sameCatalogPagePath = (left, right, prefix) => {
    const normalizedLeft = normalizedPath(left);
    const normalizedRight = normalizedPath(right);
    if (normalizedLeft === normalizedRight) {
      return true;
    }
    const normalizedPrefix = normalizedPath(prefix);
    const pageKey = (pathname) => {
      if (!pathname.startsWith(normalizedPrefix)) {
        return null;
      }
      const suffix = pathname.slice(normalizedPrefix.length);
      const id = suffix.match(/^(\d+)-/);
      if (!id) {
        return null;
      }
      const episode = suffix.match(/-s\d{2}e\d{2}$/);
      return id[1] + (episode ? episode[0] : "");
    };
    const leftKey = pageKey(normalizedLeft);
    return leftKey !== null && leftKey === pageKey(normalizedRight);
  };
  const parseDuration = (value) => {
    const match = value.match(/(?:^|\D)(\d{1,2}):(\d{2})(?::(\d{2}))?/);
    if (match) {
      const first = Number(match[1]);
      const second = Number(match[2]);
      const third = match[3] ? Number(match[3]) : null;
      return third === null ? first * 60 + second : first * 3600 + second * 60 + third;
    }
    const hours = Number((value.match(/(\d+)\s*(?:h|godz)/i) || [])[1] || 0);
    const minutes = Number((value.match(/(\d+)\s*(?:m|min)/i) || [])[1] || 0);
    const seconds = Number((value.match(/(\d+)\s*(?:s|sek)/i) || [])[1] || 0);
    return hours || minutes || seconds ? hours * 3600 + minutes * 60 + seconds : null;
  };
  const parseDownloads = (value) => {
    const count = String.raw`([\d.,]+(?:\s+\d{3})*)`;
    const labels = String.raw`(?:pobrań|pobrania|pobrano|downloads?)`;
    const patterns = [
      new RegExp(labels + "\\s*[:\\-]?\\s*" + count, "i"),
      new RegExp(count + "\\s*" + labels, "i")
    ];
    for (const pattern of patterns) {
      const match = value.match(pattern);
      if (match) {
        const digits = match[1].replace(/\D/g, "");
        if (digits) {
          return Number(digits);
        }
      }
    }
    return null;
  };
  const parsePlainDownloadCount = (value) => {
    const normalized = value.trim();
    if (/^\d+(?:[\s.,]\d{3})*$/.test(normalized)) {
      const digits = normalized.replace(/\D/g, "");
      return digits ? Number(digits) : null;
    }
    return null;
  };
  const parseCandidates = (html) => {
    const documentContent = new DOMParser().parseFromString(html, "text/html");
    const candidates = [];
    const seen = new Set();
    for (const anchor of documentContent.querySelectorAll('a[href^="napiprojekt:"]')) {
      const match = anchor.getAttribute("href").match(/^napiprojekt:([0-9a-fA-F]{32})$/);
      if (!match || seen.has(match[1])) {
        continue;
      }
      const row = anchor.closest("tr, li, [role='row']") || anchor.parentElement || anchor;
      const paragraphs = Array.from(row.querySelectorAll("p"), (paragraph) => paragraph.textContent.trim());
      const attributes = [row.getAttribute("title") || "", anchor.getAttribute("title") || ""];
      for (const item of row.querySelectorAll("[title]")) {
        attributes.push(item.getAttribute("title") || "");
      }
      const rowText = [attributes.join(" "), paragraphs.join(" "), row.textContent || ""].join(" ");
      const duration = parseDuration(paragraphs[3] || "") || parseDuration(rowText);
      const cells = Array.from(row.children).filter((cell) => cell.tagName === "TD");
      const lastCellText = cells.length ? cells[cells.length - 1].textContent || "" : paragraphs[paragraphs.length - 1] || "";
      const downloads = parseDownloads(rowText) ?? parsePlainDownloadCount(lastCellText);
      seen.add(match[1]);
      candidates.push({
        movie_hash: match[1],
        duration_seconds: duration,
        downloads,
        catalog_order: candidates.length
      });
    }
    return candidates;
  };

  try {
    if (job.catalog_url) {
      const requestedUrl = new URL(job.catalog_url);
      if (
        requestedUrl.protocol !== "https:" ||
        !["napiprojekt.pl", "www.napiprojekt.pl"].includes(requestedUrl.hostname)
      ) {
        return { request_id: job.request_id, status: "error", message: "Invalid Napiprojekt catalog URL" };
      }
      if (requestedUrl.hostname === "napiprojekt.pl") {
        requestedUrl.hostname = "www.napiprojekt.pl";
      }
      const catalogUrl = requestedUrl.href;
      const currentUrl = new URL(location.href);
      if (
        currentUrl.origin === requestedUrl.origin &&
        sameCatalogPagePath(
          currentUrl.pathname,
          requestedUrl.pathname,
          CATALOG_PAGE_PATH_PREFIX
        ) &&
        currentUrl.search === requestedUrl.search
      ) {
        const pageText = document.body ? document.body.innerText : "";
        if (looksLikeChallenge(pageText)) {
          return {
            request_id: job.request_id,
            status: "verification",
            message: "Napiprojekt catalog page is showing a verification challenge",
            resume_page_url: catalogUrl
          };
        }
        return {
          request_id: job.request_id,
          status: "ok",
          catalog_url: catalogUrl,
          candidates: parseCandidates(document.documentElement.outerHTML)
        };
      }

      const catalog = await fetchText(catalogUrl);
      const candidates = parseCandidates(catalog.text);
      if ((catalog.status === 403 || looksLikeChallenge(catalog.text)) && candidates.length === 0) {
        setTimeout(() => location.assign(catalogUrl), 100);
        return {
          request_id: job.request_id,
          status: "verification",
          message:
            catalog.status === 403
              ? "Napiprojekt catalog request returned HTTP 403"
              : "Napiprojekt catalog response contains verification text (HTTP " + catalog.status + ")",
          resume_page_url: catalogUrl
        };
      }
      if (catalog.status >= 400 && candidates.length === 0) {
        return {
          request_id: job.request_id,
          status: "error",
          message: "Napiprojekt catalog page returned HTTP " + catalog.status
        };
      }
      return { request_id: job.request_id, status: "ok", catalog_url: catalogUrl, candidates };
    }

    if (job.resume_page_url) {
      const expected = new URL(job.resume_page_url);
      const prefix = new URL(job.catalog_page_prefix);
      const current = new URL(location.href);
      if (expected.origin !== prefix.origin || !expected.pathname.startsWith(prefix.pathname)) {
        return {
          request_id: job.request_id,
          status: "error",
          message: "Invalid Napiprojekt verification resume page"
        };
      }
      if (
        current.origin !== expected.origin ||
        !sameCatalogPagePath(current.pathname, expected.pathname, prefix.pathname)
      ) {
        return {
          request_id: job.request_id,
          status: "verification",
          message:
            "Browser did not resume on the selected catalog page (current URL: " +
            current.href +
            ")",
          resume_page_url: expected.href,
          catalog_title: job.resume_catalog_title,
          catalog_title_matcher: "filmweb-link-v2",
          filmweb_id_match: job.resume_filmweb_id_match,
          filmweb_link_url: job.resume_filmweb_link_url,
          filmweb_title_match: job.resume_filmweb_title_match
        };
      }
      if (looksLikeChallenge(document.body ? document.body.innerText : "")) {
        return {
          request_id: job.request_id,
          status: "verification",
          message: "Napiprojekt catalog page still shows a verification challenge",
          resume_page_url: expected.href,
          catalog_title: job.resume_catalog_title,
          catalog_title_matcher: "filmweb-link-v2",
          filmweb_id_match: job.resume_filmweb_id_match,
          filmweb_link_url: job.resume_filmweb_link_url,
          filmweb_title_match: job.resume_filmweb_title_match
        };
      }
      const candidates = parseCandidates(document.documentElement.outerHTML);
      return {
        request_id: job.request_id,
        status: "ok",
        catalog_url: expected.href,
        catalog_title: job.resume_catalog_title || document.title,
        catalog_title_matcher: "filmweb-link-v2",
        filmweb_id_match: job.resume_filmweb_id_match,
        filmweb_link_url: job.resume_filmweb_link_url,
        filmweb_title_match: job.resume_filmweb_title_match,
        candidates
      };
    }

    const normalizeCatalogText = (value) =>
      value
        .normalize("NFD")
        .replace(/[\u0300-\u036f]/g, "")
        .toLowerCase()
        .replace(/['’]/g, "")
        .replace(/[^a-z0-9]+/g, " ")
        .trim();
    const filmwebId = String(job.filmweb_id || "");
    const filmwebTitles = Array.isArray(job.filmweb_titles)
      ? job.filmweb_titles.map(normalizeCatalogText).filter(Boolean)
      : [];
    const searchTerms = Array.from(
      new Set(
        [
          ...(Array.isArray(job.filmweb_titles) ? job.filmweb_titles : []),
          job.form.queryString || ""
        ]
          .map((value) => String(value).trim())
          .filter(Boolean)
      )
    );
    const requestedYear = Number(job.form.queryYear) || null;
    let titleLink = null;
    let bestTitleScore = null;
    let selectedFilmwebTitleMatch = false;
    let selectedFilmwebLinkMatch = null;
    let selectedFilmwebLinkUrl = null;
    let verificationMessage = null;
    let searchErrorStatus = null;
    const filmwebIdFromUrl = (value) => {
      try {
        const url = new URL(value);
        if (!/(^|\.)filmweb\.pl$/.test(url.hostname) || !/\/(film|serial)\//.test(url.pathname)) {
          return null;
        }
        const ids = Array.from(url.pathname.matchAll(/-(\d+)(?=\/|$)/g));
        return ids.length ? ids[ids.length - 1][1] : null;
      } catch {
        return null;
      }
    };
    const relatedFilmwebUrls = (link) => {
      let parent = link.parentElement;
      for (let depth = 0; parent && depth < 8; depth += 1, parent = parent.parentElement) {
        const urls = Array.from(parent.querySelectorAll("a[href]"))
          .map((anchor) => anchor.href)
          .filter((url) => filmwebIdFromUrl(url) !== null);
        if (urls.length) {
          return Array.from(new Set(urls));
        }
      }
      return [];
    };
    for (const [searchIndex, searchTerm] of searchTerms.entries()) {
      const searchForm = { ...job.form, queryString: searchTerm };
      const search = await fetchText(job.search_url, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams(searchForm).toString()
      });
      const searchDocument = new DOMParser().parseFromString(search.text, "text/html");
      if ((search.status === 403 || looksLikeChallenge(search.text)) && !titleLink) {
        verificationMessage =
          search.status === 403
            ? "Napiprojekt search request returned HTTP 403"
            : "Napiprojekt search response contains verification text (HTTP " + search.status + ")";
        continue;
      }
      if (search.status >= 400) {
        searchErrorStatus = search.status;
        continue;
      }
      const queryTitle = normalizeCatalogText(searchTerm);
      const queryTokens = new Set(queryTitle.split(/\s+/).filter(Boolean));
      const titleLinks = Array.from(searchDocument.querySelectorAll("a.movieTitleCat[href]"));
      titleLinks.forEach((link, index) => {
        const normalizedTitle = normalizeCatalogText(link.textContent || "");
        const filmwebUrls = relatedFilmwebUrls(link);
        const filmwebContext = filmwebUrls
          .map((url) => {
            try {
              return decodeURIComponent(new URL(url).pathname.replace(/\+/g, " "));
            } catch {
              return url;
            }
          })
          .join(" ");
        const normalizedLink = normalizeCatalogText(
          (link.textContent || "") + " " + link.href + " " + filmwebContext
        );
        const nearestContext = [
          link.textContent || "",
          link.href,
          link.parentElement?.innerText || "",
          filmwebContext
        ].join(" ");
        const contextTokens = new Set(normalizeCatalogText(nearestContext).split(/\s+/).filter(Boolean));
        const years = (nearestContext.match(/\b(?:19|20)\d{2}r?\b/gi) || []).map((year) => Number(year.slice(0, 4)));
        const filmwebTitleExact = filmwebTitles.some((title) => normalizedTitle === title);
        const filmwebTitleContains = filmwebTitles.some(
          (title) => normalizedTitle.includes(title) || normalizeCatalogText(link.href).includes(title)
        );
        const matchedFilmwebUrl = filmwebUrls.find((url) => filmwebIdFromUrl(url) === filmwebId) || null;
        const score = [
          matchedFilmwebUrl ? 1 : 0,
          filmwebTitleExact ? 1 : 0,
          filmwebTitleContains ? 1 : 0,
          requestedYear && years.includes(requestedYear) ? 1 : 0,
          requestedYear && years.length && !years.includes(requestedYear) ? 0 : 1,
          queryTitle && normalizedLink.includes(queryTitle) ? 1 : 0,
          Array.from(queryTokens).filter((token) => contextTokens.has(token)).length,
          -searchIndex,
          -index
        ];
        let isBetter = !bestTitleScore;
        if (bestTitleScore) {
          for (let scoreIndex = 0; scoreIndex < score.length; scoreIndex += 1) {
            if (score[scoreIndex] !== bestTitleScore[scoreIndex]) {
              isBetter = score[scoreIndex] > bestTitleScore[scoreIndex];
              break;
            }
          }
        }
        if (isBetter) {
          titleLink = link;
          bestTitleScore = score;
          selectedFilmwebTitleMatch = filmwebTitleExact || filmwebTitleContains;
          selectedFilmwebLinkMatch = matchedFilmwebUrl ? true : filmwebUrls.length ? false : null;
          selectedFilmwebLinkUrl = matchedFilmwebUrl || filmwebUrls[0] || null;
        }
      });
    }
    if (verificationMessage && !titleLink) {
      setTimeout(() => location.assign("https://www.napiprojekt.pl/"), 100);
      return {
        request_id: job.request_id,
        status: "verification",
        message: verificationMessage
      };
    }
    if (!titleLink && searchErrorStatus) {
      return {
        request_id: job.request_id,
        status: "error",
        message: "Napiprojekt search returned HTTP " + searchErrorStatus
      };
    }

    if (!titleLink) {
      return { request_id: job.request_id, status: "ok", candidates: [] };
    }
    const titlePath = new URL(titleLink.href).pathname;
    const slug = titlePath.split("napisy-").pop().replace(/^\/|\/$/g, "");
    let pageUrl = job.catalog_page_prefix + slug;
    if (job.is_episode && Number.isInteger(job.season) && Number.isInteger(job.episode)) {
      pageUrl += "-s" + String(job.season).padStart(2, "0") + "e" + String(job.episode).padStart(2, "0");
    }

    const catalog = await fetchText(pageUrl);
    const candidates = parseCandidates(catalog.text);
    if ((catalog.status === 403 || looksLikeChallenge(catalog.text)) && candidates.length === 0) {
      setTimeout(() => location.assign(pageUrl), 100);
      return {
        request_id: job.request_id,
        status: "verification",
        message:
          catalog.status === 403
            ? "Napiprojekt catalog request returned HTTP 403"
            : "Napiprojekt catalog response contains verification text (HTTP " + catalog.status + ")",
        resume_page_url: pageUrl,
        catalog_title: titleLink.textContent.trim(),
        catalog_title_matcher: "filmweb-link-v2",
        filmweb_id_match: selectedFilmwebLinkMatch,
        filmweb_link_url: selectedFilmwebLinkUrl,
        filmweb_title_match: selectedFilmwebTitleMatch
      };
    }
    if (catalog.status >= 400 && candidates.length === 0) {
      return {
        request_id: job.request_id,
        status: "error",
        message: "Napiprojekt catalog page returned HTTP " + catalog.status
      };
    }
    return {
      request_id: job.request_id,
      status: "ok",
      catalog_url: pageUrl,
      catalog_title: titleLink.textContent.trim(),
      catalog_title_matcher: "filmweb-link-v2",
      filmweb_id_match: selectedFilmwebLinkMatch,
      filmweb_link_url: selectedFilmwebLinkUrl,
      filmweb_title_match: selectedFilmwebTitleMatch,
      candidates
    };
  } catch (error) {
    return { request_id: job.request_id, status: "error", message: error.message };
  }
}

function connectNative(bridgeUrl, token) {
  if (nativePort && activeBridgeUrl === bridgeUrl && activeBridgeToken === token) {
    return Promise.resolve();
  }
  if (nativePort) {
    const previousPort = nativePort;
    nativePort = null;
    previousPort.disconnect();
  }

  return new Promise((resolve, reject) => {
    let port;
    let connected = false;
    const timeout = setTimeout(() => {
      if (nativePort === port) {
        nativePort = null;
        port.disconnect();
      }
      reject(new Error("Timed out waiting for the native host to connect"));
    }, 15000);

    try {
      port = chrome.runtime.connectNative(NATIVE_HOST);
    } catch (error) {
      clearTimeout(timeout);
      reject(error);
      return;
    }
    nativePort = port;
    activeBridgeUrl = bridgeUrl;
    activeBridgeToken = token;

    port.onMessage.addListener((message) => {
      if (message.type === "connected") {
        connected = true;
        clearTimeout(timeout);
        resolve();
      } else if (message.type === "error") {
        clearTimeout(timeout);
        reject(new Error(message.message || "Native host failed to connect"));
      } else if (message.type === "job" && message.job) {
        runJob(message.job).catch((error) => {
          sendResult({
            request_id: message.job.request_id,
            status: "error",
            message: error.message
          });
        });
      }
    });
    port.onDisconnect.addListener(() => {
      const error = chrome.runtime.lastError;
      if (nativePort === port) {
        nativePort = null;
        activeBridgeUrl = null;
        activeBridgeToken = null;
      }
      if (!connected) {
        clearTimeout(timeout);
        const message = error ? error.message : "Native host disconnected before connecting";
        console.error("napi-py native host failed before handshake: " + message);
        reject(new Error(message));
      } else if (error) {
        console.error("napi-py native host disconnected: " + error.message);
      }
    });
    try {
      port.postMessage({ type: "attach", base_url: bridgeUrl, token });
    } catch (error) {
      clearTimeout(timeout);
      if (nativePort === port) {
        nativePort = null;
        activeBridgeUrl = null;
        activeBridgeToken = null;
      }
      port.disconnect();
      reject(error);
    }
  });
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message.type === "bridge-bootstrap") {
    connectNative(message.bridgeUrl, message.token).then(
      () => sendResponse({ connected: true }),
      (error) => sendResponse({ connected: false, error: error.message })
    );
    return true;
  }
});
