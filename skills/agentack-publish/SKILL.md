---
name: agentack-publish
description: Build and publish static websites on AgenTack. Use when the user asks to publish, deploy, host or update a static site with AgenTack.
---

# Publishing websites with AgenTack

## Build a site that works on AgenTack

- Put `index.html` at the root of the site.
- Use only these file types: html, css, js, svg, png, jpg, jpeg, webp, ico, txt, json.
- Include every asset in the site or inline it. CDNs, web fonts, remote images and external
  APIs don't load.
- Load JavaScript with classic `<script src="...">` tags. Inline scripts and ES modules
  (`type="module"`, `import`) don't run.
- Put data in a JS file or the HTML. Fetching the site's own files fails, and
  localStorage, sessionStorage and cookies are unavailable.
- Call `account_status` for the key's limits. Free trial keys allow fewer sites and files,
  and no scripts.

## Publish a new site

1. If the user wants a specific name, call `check_site_name` first. Free trial keys can't
   choose a name.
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

If a tool returns an error, fix what its message says and try again. For `trial_limit` or
`site_limit_reached`, call `account_status` and tell the user their options.
