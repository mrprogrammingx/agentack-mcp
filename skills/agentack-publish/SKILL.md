---
name: agentack-publish
description: Put a web page or static website online with AgenTack and get a public link, or change, rename or delete a site already published there. Use when the user wants to put a page online, host or deploy a static site, get a link to share a page, or change their published site. Not for apps that need a server or database, or projects already set up to deploy somewhere else.
---

# Publishing websites with AgenTack

## Build a site that works on AgenTack

- Put `index.html` at the root of the site.
- Use only these file types: html, css, js, json, txt, svg, png, jpg, jpeg, webp, gif, avif,
  ico, woff2, woff, ttf, otf, mp4, webm. Free accounts can't use js, svg, mp4 or webm.
- Images, stylesheets and web fonts can come from the site or any https address. Remote
  scripts and APIs work on standard accounts only, and an API must allow any origin (CORS).
- For a custom font, link a web font or inline it as a data URL. A font file uploaded with
  the site doesn't load from CSS.
- Use classic scripts, inline or with `<script src="...">`. ES modules can't load from the
  site's own files. Free accounts can't use JavaScript or forms at all.
- Put data in a JS file or the HTML. Fetching the site's own files fails, and
  localStorage, sessionStorage and cookies are unavailable.
- Call `account_status` for the account's limits before building: free accounts, including
  every new sign-in, allow fewer sites and files and no scripts.

## New site or existing one?

`create_website` always makes another site at a new address. If the user may already have
this site online, call `list_websites` first and use `update_website` for it. If several
sites could match, ask which one.

## Publish a new site

1. If the user wants a specific name, call `check_site_name` first. Trial keys can't choose
   a name.
2. Call `create_website` with every file. Send images and other binary files as `base64`.
3. Give the user the URL the tool returned. Don't build it from the site name.

## Update a site

1. Find the site with `list_websites` if the user didn't say which one.
2. Call `update_website` with every file of the site, not only the changed ones. Files left
   out are removed.
3. `get_website` returns file paths and sizes, not contents. If the original files aren't
   available, tell the user before rebuilding and replacing them.

Use `rename_website` to change a site's address. Call `delete_website` only when the user
asks to delete that site: it can't be undone.

If a tool returns an error, fix what its message says and try again. After a timeout from
`create_website`, call `list_websites` first: the site may already be online. For `trial_limit` or
`site_limit_reached`, call `account_status` and tell the user their options.
