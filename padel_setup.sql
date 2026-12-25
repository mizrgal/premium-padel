create extension if not exists pgcrypto;

create table if not exists padel_users (
  id uuid primary key default gen_random_uuid(),
  username text unique not null,
  phone text not null,
  password_hash text not null,
  is_admin boolean not null default false,
  bio text,
  play_side text check (play_side in ('right', 'left', 'both')),
  avatar_url text,
  created_at timestamptz default now()
);

create table if not exists padel_tournaments (
  id uuid primary key default gen_random_uuid(),
  name text not null,
  date date not null,
  level text not null,
  pairs_count int not null check (pairs_count in (4, 6, 8, 10, 12, 16)),
  groups_count int not null,
  game_target int not null check (game_target in (4, 6, 8)),
  price_per_player numeric(10,2),
  about text,
  manager text,
  location text,
  status text not null default 'open', -- open -> full -> in_progress -> completed
  winner_pair_id uuid,
  votes_revealed boolean not null default false, -- admin closed voting & published the anonymous tally
  created_by uuid references padel_users(id),
  created_at timestamptz default now()
);

-- player{1,2}_name / player{1,2}_phone are always populated (copied from the linked
-- account's username/phone at pair-creation time, or entered free-text for a guest
-- with no account) so pair display never needs to join padel_users.
create table if not exists padel_pairs (
  id uuid primary key default gen_random_uuid(),
  tournament_id uuid not null references padel_tournaments(id),
  player1_id uuid references padel_users(id),
  player1_name text not null,
  player1_phone text not null,
  player2_id uuid references padel_users(id),
  player2_name text not null,
  player2_phone text not null,
  group_number int,
  added_by uuid references padel_users(id),
  created_at timestamptz default now()
);

create table if not exists padel_matches (
  id uuid primary key default gen_random_uuid(),
  tournament_id uuid not null references padel_tournaments(id),
  stage text not null, -- group | tiebreak | quarterfinal | semifinal | final
  group_number int,
  round_number int,
  match_index int not null default 0,
  game_target int check (game_target in (4, 6, 8)),
  pair_a_id uuid references padel_pairs(id),
  pair_b_id uuid references padel_pairs(id),
  score_a int,
  score_b int,
  winner_pair_id uuid references padel_pairs(id),
  scored_at timestamptz, -- when the result was first entered: the real play order for streaks
  created_at timestamptz default now()
);
alter table padel_matches add column if not exists scored_at timestamptz;

-- a match can have any number of video links (e.g. footage from multiple angles/phones)
create table if not exists padel_match_videos (
  id uuid primary key default gen_random_uuid(),
  match_id uuid not null references padel_matches(id),
  video_url text not null,
  added_by uuid references padel_users(id),
  created_at timestamptz default now()
);

-- no login to vote - voter_name (as typed) is the only identity. One vote per person per
-- tournament, enforced case-insensitively via the unique index below; re-voting with the
-- same name updates the existing row rather than inserting a second one (see cast_vote).
create table if not exists padel_votes (
  id uuid primary key default gen_random_uuid(),
  tournament_id uuid not null references padel_tournaments(id),
  voter_name text not null,
  pair_id uuid not null references padel_pairs(id),
  created_at timestamptz default now()
);
create unique index if not exists idx_padel_votes_unique_voter
  on padel_votes (tournament_id, lower(voter_name));
-- two-stage vote for tournaments with groups: 1st+2nd per group, then overall winner +
-- runner-up (see cast_vote). pair_id still holds the winner pick.
alter table padel_votes add column if not exists picks jsonb;

-- one-off "fun superlatives" group survey, not tied to any tournament. One answer per
-- (respondent, question) - re-submitting the same name updates their answers.
create table if not exists padel_fun_survey_responses (
  id uuid primary key default gen_random_uuid(),
  respondent_name text not null,
  question_key text not null,
  answer_name text not null,
  created_at timestamptz default now()
);
create unique index if not exists idx_fun_survey_unique_voter
  on padel_fun_survey_responses (lower(respondent_name), question_key);

create table if not exists padel_fun_survey_meta (
  id int primary key default 1,
  revealed boolean not null default false,
  insights text -- admin-only free-text writeup about respondents, rendered as HTML; never
                 -- committed to the codebase since it names real people
);
insert into padel_fun_survey_meta (id, revealed) values (1, false) on conflict (id) do nothing;

-- one-off "who will win" poll for an external tournament (not a padel_tournaments row) -
-- group/candidate lists are fixed in app.py (KING_CROSS_GROUPS), not stored here. Each
-- voter picks a group winner per group (A-D), then a semifinal winner between their own A/B
-- picks and another between their own C/D picks - enforced app-side, not by a DB check (the
-- valid semifinal set depends on that same row's own group picks, not a fixed list).
create table if not exists padel_king_cross_votes (
  id uuid primary key default gen_random_uuid(),
  voter_name text not null,
  group_a_pick text not null,
  group_b_pick text not null,
  group_c_pick text not null,
  group_d_pick text not null,
  semifinal_ab_pick text not null,
  semifinal_cd_pick text not null,
  created_at timestamptz default now()
);
create unique index if not exists idx_king_cross_unique_voter
  on padel_king_cross_votes (lower(voter_name));

create table if not exists padel_king_cross_meta (
  id int primary key default 1,
  revealed boolean not null default false
);
insert into padel_king_cross_meta (id, revealed) values (1, false) on conflict (id) do nothing;

-- one-off "Americano" mixer (rotating partners, individual win tally) - the schedule
-- itself (who plays whom, which court, each round) is fixed in app.py
-- (AMERICANO_SCHEDULE), same pattern as KING_CROSS_GROUPS. This table only holds who
-- won each (round, court) match. No login - anyone with the link can record a result,
-- same open-access model as padel_votes/padel_fun_survey_responses.
create table if not exists padel_americano_results (
  id uuid primary key default gen_random_uuid(),
  round_number int not null,
  court int not null,
  winner text not null check (winner in ('a', 'b')),
  created_at timestamptz default now()
);
create unique index if not exists idx_americano_unique_match
  on padel_americano_results (round_number, court);

-- the live Americano draw (list of {round, matches}), stored so an admin can re-draw it
-- from the page without a deploy. NULL schedule = fall back to the hardcoded seed in
-- app.py (AMERICANO_SCHEDULE_DEFAULT) - see get_americano_schedule().
create table if not exists padel_americano_meta (
  id int primary key default 1,
  schedule jsonb,
  created_at timestamptz default now()
);
insert into padel_americano_meta (id, schedule) values (1, null) on conflict (id) do nothing;

-- "who will win the Americano mixer" prediction poll - same open-access, one-vote-per-name
-- model as padel_votes/padel_king_cross_votes. picked_name is one of the 20 players
-- (AMERICANO_LEFT/AMERICANO_RIGHT in app.py), not stored here since that list can change
-- with a re-draw of the mixer itself, not of who's playing.
-- each voter picks 2 players (independent of side - either or both could be "ימין"/"שמאל"),
-- so a prediction is two unordered guesses, not one row per guess.
create table if not exists padel_americano_predictions (
  id uuid primary key default gen_random_uuid(),
  voter_name text not null,
  picked_name text not null,
  picked_name_2 text,
  created_at timestamptz default now()
);
alter table padel_americano_predictions add column if not exists picked_name_2 text;
create unique index if not exists idx_americano_predict_unique_voter
  on padel_americano_predictions (lower(voter_name));

create table if not exists padel_americano_predict_meta (
  id int primary key default 1,
  revealed boolean not null default false
);
insert into padel_americano_predict_meta (id, revealed) values (1, false) on conflict (id) do nothing;

-- one-off entry list + group (house) seeding board for אופיר עמרם's enlistment tournament
-- (20 pairs, 5 houses - see /ofir-tournament). Admin manually types in each pair's two player
-- names and drags the pair into a house; group_number null means it's still in the
-- unassigned pool. name is a legacy combined "player1 / player2" display string, kept so old
-- rows still render while player1_name/player2_name get backfilled.
create table if not exists padel_ofir_pairs (
  id uuid primary key default gen_random_uuid(),
  name text not null,
  group_number int check (group_number is null or group_number between 1 and 6),
  created_at timestamptz default now()
);
alter table padel_ofir_pairs add column if not exists player1_name text;
alter table padel_ofir_pairs add column if not exists player2_name text;
alter table padel_ofir_pairs add column if not exists player1_photo_url text;
alter table padel_ofir_pairs add column if not exists player2_photo_url text;

-- hype-page video clips of אופיר, uploaded straight to Supabase Storage (same bucket as
-- avatars/photos, under ofir/videos/) - see /ofir-tournament.
create table if not exists padel_ofir_videos (
  id uuid primary key default gen_random_uuid(),
  video_url text not null,
  created_at timestamptz default now()
);

-- "who will win the whole Ofir tournament" poll - same open-access, one-vote-per-name,
-- admin-closes-to-reveal model as padel_king_cross_votes. pair_id references the pair
-- picked to win overall (padel_ofir_pairs), not a specific house/bracket result, since the
-- tournament itself is played live and not modeled match-by-match in the app.
create table if not exists padel_ofir_winner_votes (
  id uuid primary key default gen_random_uuid(),
  voter_name text not null,
  pair_id uuid not null references padel_ofir_pairs(id),
  created_at timestamptz default now()
);
create unique index if not exists idx_ofir_winner_unique_voter
  on padel_ofir_winner_votes (lower(voter_name));

create table if not exists padel_ofir_winner_meta (
  id int primary key default 1,
  revealed boolean not null default false
);
insert into padel_ofir_winner_meta (id, revealed) values (1, false) on conflict (id) do nothing;

do $$
begin
  if not exists (select 1 from pg_constraint where conname = 'winner_pair_fk') then
    alter table padel_tournaments
      add constraint winner_pair_fk foreign key (winner_pair_id) references padel_pairs(id);
  end if;
end $$;

-- pre-existing databases: allow 10-pair tournaments (single round-robin group of 10)
alter table padel_tournaments drop constraint if exists padel_tournaments_pairs_count_check;
alter table padel_tournaments
  add constraint padel_tournaments_pairs_count_check check (pairs_count in (4, 6, 8, 10, 12, 16));

-- pre-existing databases: add votes_revealed if it isn't there yet
alter table padel_tournaments add column if not exists votes_revealed boolean not null default false;

-- 8-pair/2-group tournaments can optionally keep the two 3rd/4th-place pairs from each
-- group playing each other (the "בית ניחומים") once the top two cross over to the
-- semifinal, instead of being done for the day - see TOURNAMENT_FORMATS' "-cons" variant.
alter table padel_tournaments add column if not exists has_consolation boolean not null default false;

create index if not exists idx_padel_pairs_tournament on padel_pairs(tournament_id);
create index if not exists idx_padel_matches_tournament on padel_matches(tournament_id);
create index if not exists idx_padel_match_videos_match on padel_match_videos(match_id);
create index if not exists idx_padel_votes_tournament on padel_votes(tournament_id);
create index if not exists idx_fun_survey_question on padel_fun_survey_responses(question_key);
