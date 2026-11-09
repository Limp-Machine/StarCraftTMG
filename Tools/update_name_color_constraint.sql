-- Allow nickname color effects introduced in the profile color palette.
-- Run once in Supabase SQL Editor before saving effect colors such as orca,
-- chrome, rainbow, split-purple, etc.

alter table public.players
drop constraint if exists players_name_color_hex_check;

alter table public.players
add constraint players_name_color_hex_check
check (
    name_color is null
    or name_color::text = ''
    or name_color::text ~ '^#[0-9A-Fa-f]{6}$'
    or lower(name_color::text) = any (
        array[
            'chrome',
            'sunset',
            'gold',
            'rainbow',
            'anaglyph-3d',
            'light-3d',
            'aetheral',
            'split-red',
            'split-spring',
            'split-lime',
            'split-turquoise',
            'split-teal',
            'split-navy',
            'split-emerald',
            'orca',
            'split-purple'
        ]
    )
);
