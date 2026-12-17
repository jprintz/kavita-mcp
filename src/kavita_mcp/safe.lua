-- Only plain, passive content reaches the EPUB. Kavita's web reader puts book
-- pages into the DOM without sanitising them (0.9.1, bypassSecurityTrustHtml),
-- and pandoc would otherwise pass raw HTML, attributes and link targets through
-- as written.

-- Images: embedded raster images (data: URIs, no SVG, which can carry script)
-- and images uploaded with upload_part, named by their bare file name
-- ("chart.png" or "images/chart.png"). kavita-mcp lists the uploaded names in
-- images.txt; this filter hands pandoc a short placeholder for each, which
-- kavita-mcp swaps for the real file after pandoc, so pandoc never reads a file
-- and large images never pass through it. Any other image (a URL, a path)
-- becomes its alt text, so pandoc never fetches or reads a file for it.
local SAFE_IMAGE = {
  ["image/png"] = true, ["image/jpeg"] = true, ["image/jpg"] = true,
  ["image/gif"] = true, ["image/webp"] = true,
}
local EXT_MIME = {
  png = "image/png", jpg = "image/jpeg", jpeg = "image/jpeg",
  gif = "image/gif", webp = "image/webp",
}
local PLACEHOLDER = "kavita-mcp-image:"

-- Raw HTML: only these bare tags (no attributes), e.g. <sub>2</sub> or <br>.
local SIMPLE_TAG = {
  br = true, sub = true, sup = true, b = true, i = true, em = true,
  strong = true, u = true, s = true, kbd = true, small = true,
}

-- Event handlers, inline styles (url(...) fetches) and stray src/href attributes.
local function scrub(el)
  local drop = {}
  for key, _ in pairs(el.attributes) do
    local k = key:lower()
    if k:sub(1, 2) == "on" or k == "style" or k == "src" or k == "href" or k:sub(1, 5) == "xmlns" then
      table.insert(drop, key)
    end
  end
  for _, key in ipairs(drop) do
    el.attributes[key] = nil
  end
  return el
end


local uploaded = {}
do
  local f = io.open("images.txt", "r")
  if f then
    for line in f:lines() do
      if line ~= "" then uploaded[line] = true end
    end
    f:close()
  end
end

-- What the filter saw, for kavita-mcp's answer: uploaded images used (with how
-- often), referenced names that were not uploaded, and images dropped.
local used, missing, dropped = {}, {}, {}

local function local_name(src)
  local name = src:gsub("^%./", ""):gsub("^images/", "")
  if name:match("^[%w][%w._-]*$") and not name:find("..", 1, true) then
    local ext = name:match("%.([%w]+)$")
    if ext and EXT_MIME[ext:lower()] then
      return name, EXT_MIME[ext:lower()]
    end
  end
  return nil
end

function Image(el)
  local mime = el.src:match("^data:([%w/+.-]+);base64,")
  if mime then
    if SAFE_IMAGE[mime:lower()] then
      return scrub(el)
    end
    table.insert(dropped, "data:" .. mime .. " (not a PNG, JPEG, GIF or WebP image)")
    return pandoc.Span(el.caption)
  end
  local name, ext_mime = local_name(el.src)
  if name and uploaded[name] then
    if not used[name] then
      pandoc.mediabag.insert(name, ext_mime, PLACEHOLDER .. name)
      used[name] = 0
    end
    used[name] = used[name] + 1
    el.src = name
    return scrub(el)
  end
  if name then
    missing[name] = true
  else
    local src = el.src
    if #src > 120 then src = src:sub(1, 117) .. "..." end
    table.insert(dropped, src)
  end
  return pandoc.Span(el.caption)
end

local function keys(t)
  local out = {}
  for k, _ in pairs(t) do table.insert(out, k) end
  table.sort(out)
  return out
end

function Pandoc(doc)
  local f = io.open("images-report.json", "w")
  if f then
    f:write(pandoc.json.encode({ used = used, missing = keys(missing), dropped = dropped }))
    f:close()
  end
  return doc
end

-- Links: web, mail and in-book targets only; anything else (javascript:, data:,
-- relative files) keeps its text and loses the link.
function Link(el)
  local target = el.target:lower()
  if target:match("^https?://") or target:match("^mailto:") or target:sub(1, 1) == "#" then
    return scrub(el)
  end
  return pandoc.Span(el.content)
end

function RawInline(el)
  local tag = el.text:lower():match("^<%s*/?%s*(%a+)%s*/?%s*>$")
  if el.format:match("^html") and tag and SIMPLE_TAG[tag] then
    return el
  end
  return {}
end

function RawBlock(el)
  return {}
end

Span = scrub
Div = scrub
Header = scrub
Code = scrub
CodeBlock = scrub
Table = scrub
Figure = scrub
