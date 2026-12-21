-- ============================================================================
-- 0074 -- Message templates: image header and media-card carousel (T1054)
-- ============================================================================
-- Not applied by this change. Ships only after owner approval; the application detects the new
-- columns (like 0065's marks table) and behaves exactly as before while they are absent: the
-- template editor hides the Image and Carousel choices and every query keeps its old column list.
--
-- Additive only: five new columns and six check constraints that the existing rows satisfy on public.whatsapp_templates, each nullable or defaulted, so no
-- existing row changes and no data step is needed (a NULL header_format means "as before": TEXT when
-- header_text is set, otherwise none). No existing policy, grant, constraint, index or function is
-- changed; the table-level grant to app_backend already covers the new columns.
--
--   header_format        NULL | NONE | TEXT | IMAGE
--   header_image_url     the https example image (and the default image of a send)
--   header_image_handle  Meta's header_handle from the Resumable Upload API (set at submit time)
--   template_type        standard | carousel (carousel is MARKETING only)
--   cards                jsonb array of 0-10 carousel cards (image, body, buttons)
--
-- Rollback (nothing else references the columns; run only if the code that reads them is reverted):
--   alter table public.whatsapp_templates
--     drop column cards, drop column template_type, drop column header_image_handle,
--     drop column header_image_url, drop column header_format;
--   (dropping a column drops the check constraints that mention it).

do $$
begin
  if pg_catalog.to_regclass('public.whatsapp_templates') is null then
    raise exception using errcode = '55000',
      message = '0074 pre-check: migration 0055 (whatsapp_templates) must be applied first';
  end if;
end
$$;

alter table public.whatsapp_templates
  add column header_format       text,
  add column header_image_url    text,
  add column header_image_handle text,
  add column template_type       text  not null default 'standard',
  add column cards               jsonb not null default '[]'::jsonb;

alter table public.whatsapp_templates
  add constraint whatsapp_templates_header_format_check
    check (header_format is null or header_format in ('NONE', 'TEXT', 'IMAGE')),
  add constraint whatsapp_templates_template_type_check
    check (template_type in ('standard', 'carousel')),
  add constraint whatsapp_templates_cards_check
    check (jsonb_typeof(cards) = 'array' and jsonb_array_length(cards) <= 10),
  -- Meta allows carousel templates in the Marketing category only.
  add constraint whatsapp_templates_carousel_marketing_check
    check (template_type = 'standard' or category = 'MARKETING'),
  add constraint whatsapp_templates_media_header_check
    check ((header_format is distinct from 'IMAGE' or header_text is null)
           and (header_image_url is null
                or (header_image_url ~ '^https://.' and header_image_url !~ '[[:space:]@]'
                    and char_length(header_image_url) <= 2000))
           and (header_image_handle is null or char_length(header_image_handle) <= 2000)),
  add constraint whatsapp_templates_carousel_shape_check
    check (template_type = 'standard'
           or (header_text is null and coalesce(header_format, 'NONE') = 'NONE'));
