import { element, toast } from "../../utils/dom.js";
import { copyText } from "../../utils/clipboard.js";
import { trackAnchoredMenu } from "../../utils/anchored-menu.js";
import { mountIcons } from "../../components/icons.js";
import { t } from "../../i18n.js";
import { promptContextText } from "./prompt-context.js";

export function messageActionIcon(name) {
  return element("span", { className: "icon", attrs: { "data-icon": name, "aria-hidden": "true" } });
}

// Provisional and recorded messages use the same controls and hit targets.
export function messageActionButton(icon, label, description, actionRef, onClick) {
  const button = element("button", { className: "timeline-action-button", attrs: {
    type: "button", title: label, "aria-label": description, "data-timeline-action": actionRef,
  } }, [messageActionIcon(icon)]);
  button.addEventListener("click", onClick);
  mountIcons(button);
  return button;
}

// Keep retry under the owning turn so a timeline refresh cannot leave a
// floating command targeting the previous conversation.
export function messageRetryMenu(retry, actionRef) {
  const label = t("timeline.moreActions", {}, "更多操作");
  const menu = element("div", { className: "session-menu timeline-retry-menu",
    attrs: { role: "menu", "aria-label": label } }, [retry]);
  menu.hidden = true;
  retry.setAttribute("role", "menuitem");
  retry.append(t("timeline.retryTurn", {}, "重试此回合"));
  let stop;
  function close(restore = false) {
    if (menu.hidden) return;
    stop?.(); stop = null;
    menu.hidden = true;
    more.setAttribute("aria-expanded", "false");
    if (restore) more.focus({ preventScroll: true });
  }
  function open() {
    if (more.getAttribute("aria-disabled") === "true" || !menu.hidden) return;
    menu.hidden = false;
    more.setAttribute("aria-expanded", "true");
    stop = trackAnchoredMenu(menu, more, { align: "start", gap: 6, onOutside: close });
    retry.focus({ preventScroll: true });
  }
  const more = messageActionButton("more", label, label, actionRef,
    () => menu.hidden ? open() : close(true));
  more.setAttribute("aria-haspopup", "menu");
  more.setAttribute("aria-expanded", "false");
  more.setAttribute("data-timeline-command", "");
  more.setAttribute("aria-disabled", retry.getAttribute("aria-disabled"));
  const group = element("div", { className: "timeline-more" }, [more, menu]);
  group.addEventListener("focusout", event => {
    if (!group.contains(event.relatedTarget)) close();
  });
  group.addEventListener("keydown", event => {
    if (event.key === "Escape" && !menu.hidden) {
      event.preventDefault(); event.stopPropagation(); close(true);
    } else if (["ArrowUp", "ArrowDown"].includes(event.key)) {
      event.preventDefault(); open();
    } else if (event.repeat && ["Enter", " "].includes(event.key)) event.preventDefault();
  });
  retry.addEventListener("click", event => {
    if (menu.hidden || !group.isConnected) event.stopImmediatePropagation();
    else close(true);
  }, true);
  return group;
}

export function messageCopyButton(resolve, { mainReply = false, actionRef } = {}) {
  const label = mainReply ? t("timeline.copyMainReply", {}, "复制主要回复") : t("timeline.copyMessage", {}, "复制消息");
  let copying = false;
  const button = messageActionButton("copy", label, label, actionRef, async () => {
    if (copying) return;
    copying = true; button.setAttribute("aria-disabled", "true");
    try {
      const resolved = await resolve();
      await copyText(promptContextText(resolved.text));
      toast(resolved.complete ? t("timeline.messageCopied", {}, "消息已复制") : t("timeline.visibleMessageCopied", {}, "已复制可见部分"));
    } catch (error) {
      if (error?.name !== "AbortError") toast(t("timeline.messageCopyFailed", {}, "无法复制消息"), "error");
    } finally { copying = false; button.setAttribute("aria-disabled", "false"); }
  });
  return button;
}
