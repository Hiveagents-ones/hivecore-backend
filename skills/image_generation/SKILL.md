---
name: image_generation
description: "Image sourcing strategy: prototype assets → free stock → AI generation via MCP"
tags: [image, generation, ai, photo, illustration, design, visual]
---

# Image Sourcing Strategy

When your task requires images (photos, illustrations, avatars, hero images, etc.), follow this priority order:

## Priority 1: Use Prototype / Design Assets

Check if the project's shared directory (`/workspace/shared/prototypes/`) contains design files with image assets. If design prototypes were provided, extract and use those images first.

```bash
ls /workspace/shared/prototypes/ 2>/dev/null
```

## Priority 2: Free Stock Images (No Copyright Issues)

Use high-quality, license-free image sources. These are fast, reliable, and legally safe:

| Source | URL Pattern | Use Case |
|--------|-------------|----------|
| **Unsplash** | `https://images.unsplash.com/photo-{id}?w={width}&h={height}&fit=crop` | Professional photos |
| **Picsum** | `https://picsum.photos/{width}/{height}` | Random placeholder photos |
| **UI Faces** | `https://randomuser.me/api/portraits/{gender}/{id}.jpg` | Avatar / headshot |
| **Placeholder** | `https://placehold.co/{width}x{height}/{bg}/{text}` | Solid color placeholder |

For keyword-based search, use Unsplash Source API:
```
https://source.unsplash.com/{width}x{height}/?{keyword}
```

Example - coffee shop hero image:
```html
<img src="https://images.unsplash.com/photo-1495474472287-4d71bcdd2085?w=1200&h=600&fit=crop" alt="Coffee shop" />
```

Example - professional avatar:
```html
<img src="https://randomuser.me/api/portraits/men/32.jpg" alt="Alex" />
```

## Priority 3: AI Image Generation (MCP Tool)

When stock images don't fit the specific requirement (e.g., custom product shots, unique branded visuals, specific compositions not available in stock), use the `text_to_image` MCP tool from the `multimodal` server.

### How to Use

```
Tool: text_to_image
Parameters:
  prompt: "Detailed English description of the image"
  aspect_ratio: "1:1" | "16:9" | "4:3" | "3:2" | "2:3" | "3:4" | "9:16"
  n: 1
```

Returns JSON with `image_urls` array. Use the URL directly in `<img src="...">`.

### When AI Generation is the Right Choice

- Custom product mockups that don't exist in stock
- Branded visuals with specific color schemes / compositions
- Artistic illustrations matching a unique style
- When the user explicitly asks for "AI generated" images

### Prompt Tips

- Be specific: `"Professional headshot of a young Asian male software engineer, wearing dark casual outfit, neutral gray background, soft studio lighting, shallow depth of field"`
- Include style: `"photorealistic"`, `"flat design"`, `"watercolor"`, `"minimalist"`
- Specify composition: `"close-up"`, `"full body"`, `"bird's eye view"`

## NEVER Do

- Write SVG code to "draw" photos or realistic images
- Use Python/Pillow to programmatically generate pixel art as a substitute for real photos
- Use base64-encoded placeholder images
- Leave `<img>` tags with broken or empty `src`
