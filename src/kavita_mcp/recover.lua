-- Turns a published EPUB back into plain markdown, for update_document on a
-- report published before kavita-mcp kept each report's source: the sections,
-- ids and navigation pandoc wrote into the EPUB go, and images keep their file
-- name ("media/file0.png" -> "file0.png"), which kavita-mcp stores as an image.

function Div(el)
  return el.content
end

function Span(el)
  return el.content
end

function Header(el)
  el.identifier = ""
  el.classes = {}
  el.attributes = {}
  return el
end

function CodeBlock(el)
  local classes = {}
  for _, c in ipairs(el.classes) do
    if c ~= "sourceCode" then table.insert(classes, c) end
  end
  el.identifier = ""
  el.classes = classes
  el.attributes = {}
  return el
end

function Image(el)
  el.src = el.src:match("([^/]+)$") or el.src
  el.identifier = ""
  el.classes = {}
  el.attributes = {}
  return el
end

function Link(el)
  el.identifier = ""
  el.classes = {}
  el.attributes = {}
  -- Links into another chapter file ("ch002.xhtml#x") don't survive a rebuild.
  if el.target:match("^[%w_-]+%.xhtml") then
    return el.content
  end
  return el
end

function RawInline(el)
  return {}
end

-- Runs last: the navigation document's landmarks (between raw <nav> and
-- </nav> blocks), other raw HTML, and paragraphs left empty.
function Pandoc(doc)
  local blocks, in_nav = {}, false
  for _, b in ipairs(doc.blocks) do
    if b.t == "RawBlock" and b.text:match("^<nav[%s>]") then
      in_nav = true
    elseif b.t == "RawBlock" and b.text:match("^</nav>") then
      in_nav = false
    elseif not in_nav then
      table.insert(blocks, b)
    end
  end
  doc.blocks = blocks
  return doc:walk({
    RawBlock = function() return {} end,
    Para = function(el) if #el.content == 0 then return {} end end,
    Plain = function(el) if #el.content == 0 then return {} end end,
  })
end
