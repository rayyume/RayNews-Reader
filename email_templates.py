"""Shared HTML email layout. Keep essential styles inline for limited mail readers."""

from datetime import date
from html import escape

from public_urls import public_site_origin


# Solid light backgrounds work without gradients or media queries. In dark mode
# override both parts of each foreground/background pair, including inline styles.
_STYLES = """
:root{color-scheme:light dark;supported-color-schemes:light dark}
.rn-wrap{
  background-image:linear-gradient(transparent 20%,#f3f5fb),radial-gradient(ellipse 84% 96% at 36% -43%,transparent 98%,#ffffffa6 99%,transparent 100%),linear-gradient(120deg,#cde9ff,#e0e5ff 55%,#f9deee);
  background-repeat:no-repeat;background-size:100% 200px
}
.rn-card{box-shadow:0 12px 28px -8px #364b8720}
.rn-digest{
  background:linear-gradient(#fff,#fff) padding-box,linear-gradient(133deg,#4aafff,#8774ff 30%,#ef7ccc 53%,#ffa46a 75%,#829fff) border-box;
  border-color:transparent!important;
  box-shadow:-3px -3px 14px -6px #528eff77,4px 4px 15px -7px #ff85ce80,0 10px 26px -10px #364b8720
}
.rn-body h1,.rn-body h2,.rn-body h3,.rn-body h4,.rn-body h5,.rn-body h6{
  color:#141d33;line-height:1.45;margin:18px 0 8px
}
.rn-body h1{font-size:20px}.rn-body h2{font-size:18px}.rn-body h3{font-size:16px}
.rn-body h4,.rn-body h5,.rn-body h6{font-size:15px}
.rn-body strong{color:#141d33}
.rn-body p{margin:9px 0}
.rn-body ul,.rn-body ol{padding-left:1.55em;margin:8px 0 14px}
.rn-body li{margin:5px 0;padding-left:3px}
.rn-body li::marker,.rn-body a{color:#095dce}
.rn-body a{text-decoration:underline;text-underline-offset:3px}
.rn-body blockquote{border-left:3px solid #206ace;background-color:#eff4ff;border-radius:0 12px 12px 0;padding:10px 13px;margin:17px 0;font-size:14px}
.rn-body blockquote p{margin:0}
.rn-body code,.rn-body pre{font:13px/1.75 Menlo,Consolas,monospace;background-color:#eff4ff;border-radius:5px;padding:2px 4px}
.rn-body code{color:#095dce}
.rn-body pre{white-space:pre-wrap;overflow-wrap:anywhere;border-radius:13px;padding:12px;margin:12px 0}
.rn-body pre code{background:transparent;color:inherit;padding:0}
.rn-body table{border-collapse:separate;border-spacing:0;table-layout:fixed;width:100%}
.rn-body .md-table{overflow:hidden;border-radius:13px;border:1px solid #dbe3f2;margin:12px 0 19px;font-size:13px}
.md-table th,.md-table td{padding:9px 10px}
.md-table th:not([align]){text-align:left}
.md-table th{background-color:#eff4ff}
.md-table td{border-top:1px solid #dbe3f2}
.rn-body img{display:block;max-width:100%;height:auto;border-radius:14px;margin:15px auto}
.rn-body hr{border:0;border-top:1px solid #dbe3f2;margin:18px 0}
.summary h2{color:#095dce;font-size:16px}
.summary table+h2{border-top:1px solid #dbe3f2;padding-top:16px;margin-top:12px}
.summary a{white-space:normal;font-size:13px;font-weight:600}
.summary .rn-source{white-space:nowrap;text-decoration:none}
.rn-headline{margin-bottom:3px;line-height:1.5;font-size:15px}
.rn-info{padding:14px 16px;border-radius:16px;background-color:#eff4ff;margin-top:16px}
.rn-info p{margin:4px 0}
@media screen and (max-width:355px){
  .rn-wrap{padding:14px 10px 20px!important}.rn-card{padding:18px 14px!important}
  .rn-date{font-size:11px!important}.rn-code{font-size:25px!important}
}
@media (prefers-color-scheme:dark){
  .rn-page{background-color:#121522!important}
  .rn-wrap{background-image:linear-gradient(transparent 20%,#121522),radial-gradient(ellipse 84% 96% at 36% -43%,transparent 98%,#accaff66 99%,transparent 100%),linear-gradient(122deg,#234976,#393e79 55%,#643e64)!important}
  .rn-card{background-color:#212738!important;border-color:#393f53!important}
  .rn-digest{background:linear-gradient(#212738,#212738) padding-box,linear-gradient(133deg,#4aafff,#8774ff 30%,#ef7ccc 53%,#ffa46a 75%,#829fff) border-box!important;border-color:transparent!important}
  .rn-brand,.rn-title,.rn-body strong,.rn-body h1,.rn-body h2,.rn-body h3,.rn-body h4,.rn-body h5,.rn-body h6{color:#f4f6ff!important}
  .rn-body,.rn-date{color:#d4dcec!important}
  .rn-footer{color:#abb9d3!important}
  .rn-label img{background-color:#cfddfa!important}
  .rn-label,.rn-body a,.rn-body li::marker,.rn-body code,.rn-body .rn-code,.rn-body .rn-num,.rn-body.summary h2{color:#91c2ff!important}
  .rn-info,.rn-body blockquote,.rn-body code,.rn-body pre,.md-table th,.rn-num{background-color:#2b354e!important}
  .rn-body pre code{background-color:transparent!important;color:inherit!important}
  .rn-body blockquote{border-color:#91c2ff}
  .rn-body .md-table,.md-table td,.rn-body hr,.summary table+h2{border-color:#393f53}
}
"""


def _layout(title: str, content_html: str, footer: str, *, label: str = "",
            icon: str = "bell", digest: bool = False, link: bool = False,
            day: date | None = None) -> str:
    """content_html must already be escaped or sanitized by the caller."""
    origin = escape(public_site_origin() or "")

    def image(path: str, size: int, style: str = "") -> str:
        if not origin:
            return ""
        return (f'<img src="{origin}/{path}" alt="" width="{size}" height="{size}" '
                f'style="vertical-align:middle;margin-right:8px;{style}">')

    logo = image("android-chrome-192x192.png?v=3", 34, "border-radius:10px")
    heading = escape(title)
    label_html = ""
    if digest:
        heading = image("mail/ai.png", 28) + heading
    elif label:
        mark = image(f"mail/{icon}.png", 18, "padding:7px;border-radius:50%;background-color:#eff4ff")
        label_html = (f'<div class="rn-label" style="color:#095dce;font-size:12px;font-weight:700;'
                      f'line-height:32px;margin-bottom:13px">{mark}{escape(label)}</div>')
    button = ""
    if link and origin:
        button = (f'<a href="{origin}/" style="display:block;margin-top:20px;background-color:#0964d7;'
                  'color:#fff;border-radius:30px;font-size:14px;font-weight:700;text-align:center;'
                  'padding:11px;text-decoration:none">打开 RayNews</a>')
    sent = day or date.today()
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<style>{_STYLES}</style></head>
<body class="rn-page" style="margin:0;background-color:#f3f5fb">
<div class="rn-wrap rn-page" style="max-width:568px;margin:0 auto;padding:19px 16px 24px;background-color:#f3f5fb;font:15px/1.65 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
<tr><td class="rn-brand" style="padding:4px 0 22px 6px;font-size:19px;font-weight:800;letter-spacing:-.65px;color:#141d33">{logo}RayNews</td>
<td class="rn-date" align="right" style="padding:4px 6px 22px 0;font-size:12px;color:#37445d">{sent.year} 年 {sent.month} 月 {sent.day} 日</td></tr></table>
<div class="rn-card{' rn-digest' if digest else ''}" style="padding:22px 20px;background-color:#fff;border:1px solid #e5eaf4;border-radius:23px;word-wrap:break-word;overflow-wrap:anywhere">
{label_html}<h1 class="rn-title" style="margin:0;font-size:24px;line-height:1.4;color:#141d33;letter-spacing:-.45px">{heading}</h1>
<div class="rn-body{' summary' if digest else ''}" style="margin-top:11px;color:#37445d;font-size:15px;line-height:1.75">{content_html}</div>
{button}</div>
<div class="rn-footer" style="padding:19px 4px 0;text-align:center;color:#586681;font-size:12px">{escape(footer)}</div>
</div></body></html>"""


def daily_digest(content_html: str, day: date) -> str:
    return _layout("每日总结", content_html, "由 RayNews AI 自动生成", digest=True, link=True, day=day)


def notification(title: str, content_html: str) -> str:
    return _layout(title, content_html, "你也可以在 RayNews 的「我的通知」中查看此消息",
                   label="站内通知", link=True)


def invitation(email: str, code: str) -> str:
    body = f"""<p>申请邮箱<br><strong>{escape(email)}</strong></p>
<div class="rn-info" style="text-align:center;margin:20px 0 17px;padding:20px 0">
一次性邀请码<br><strong class="rn-code" style="color:#095dce;font:700 30px/1.55 Menlo,Consolas,monospace;letter-spacing:.12em">{escape(code)}</strong></div>
<p>确认申请后，请将邀请码发给这位用户。注册成功后，邀请码自动失效。</p>"""
    return _layout("新用户申请邀请码", body, "RayNews · 此邮件仅发送给管理员", label="管理员通知", icon="key")


def registration(user: dict) -> str:
    fields = [("邮箱", user.get("email")), ("昵称", user.get("nickname") or "未设置"),
              ("角色", user.get("role")), ("时间", user.get("created_at"))]
    rows = "".join(f"<p>{key}　<strong>{escape(str(value or ''))}</strong></p>" for key, value in fields)
    return _layout("新用户已注册", f'<div class="rn-info">{rows}</div>',
                   "此邮件仅用于管理员获知注册结果，不包含密码、验证码或令牌。", label="管理员通知")


def cleanup(task: dict, elapsed: int) -> str:
    body = f"""<div class="rn-info">
<p>已删除文章：{int(task['deleted'])} / {int(task['total'])}</p>
<p>已删除图片缓存：{int(task['images_deleted'])}</p>
<p>耗时：{elapsed} 秒</p><p>错误：{escape(str(task['errors']))}</p></div>"""
    return _layout(f"清理任务{task['status']}", body, "RayNews · 系统维护", label="任务通知")


def test_message() -> str:
    return _layout("配置成功", "这是一封来自 RayNews 的测试邮件，通知功能正常工作。",
                   "RayNews · 邮件推送测试", label="测试通知", link=True)
