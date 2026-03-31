---
name: image_generation
description: "AI image generation via MCP multimodal tools - always use this instead of SVG/code for image creation"
tags: [image, generation, ai, photo, illustration, design, visual]
---

# AI Image Generation

## Core Rule

**When you need to create, generate, or include any image (photo, illustration, icon, logo, poster, product shot, etc.), you MUST use the `text_to_image` MCP tool from the `multimodal` server. NEVER write SVG code, generate base64 images, or use placeholder images.**

## How to Use

Call the `text_to_image` tool with these parameters:

- **prompt** (required): Detailed English description of the image. Be specific about style, composition, lighting, colors, and subject.
- **aspect_ratio** (optional): One of `1:1`, `16:9`, `4:3`, `3:2`, `2:3`, `3:4`, `9:16`, `21:9`. Default `1:1`.
- **n** (optional): Number of images to generate (1-9). Default 1.

The tool returns a JSON string containing `image_urls` - use these URLs directly in your code (e.g., `<img src="...">`, `background-image: url(...)`, etc.).

## Prompt Crafting Guidelines

### Good Prompts
- Specific and descriptive: `"Professional product photography of a white cotton t-shirt with teal (#81D8D0) collar trim, flat lay on pure white background, soft studio lighting, minimalist style"`
- Include style keywords: `"photorealistic"`, `"flat design"`, `"watercolor"`, `"minimalist"`, `"3D render"`
- Specify composition: `"close-up"`, `"full body"`, `"bird's eye view"`, `"centered"`

### Bad Prompts
- Too vague: `"a shirt"`, `"coffee"`, `"logo"`
- No style guidance: `"make an image of a store"`

## When to Use

- Product photos / mockups
- Hero images for websites
- Illustrations and artwork
- Logo concepts
- Background images
- Marketing materials (posters, banners)
- Any visual content that requires photographic or artistic quality

## When NOT to Use

- Simple geometric shapes (use CSS/SVG)
- Icons from icon libraries (use icon fonts or SVG icon sets)
- Charts and graphs (use charting libraries)
- Screenshots or UI mockups (these are layout tasks)

## Example

```
// Need a hero image for a coffee shop website
// Use text_to_image MCP tool:
prompt: "Warm cozy coffee shop interior, morning sunlight streaming through large windows, wooden tables, steaming latte art in foreground, bokeh background, editorial photography style, warm brown tones"
aspect_ratio: "16:9"
n: 1
```

Then use the returned URL in your HTML/CSS:
```html
<img src="{returned_url}" alt="Coffee shop interior" class="w-full h-96 object-cover" />
```
