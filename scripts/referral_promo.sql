-- PostgreSQL. Отчёт за акцию, даты по Москве. Только агрегаты.
BEGIN READ ONLY;
SET LOCAL TIME ZONE 'Europe/Moscow';
SET LOCAL statement_timeout = '15s';

WITH rewards AS (
    SELECT reward.user_id AS inviter, payment.user_id AS friend,
           payment.completed_at AS paid_at, payment.id AS payment_id,
           abs(payment.amount_kopeks) AS gross,
           payment.refunded_kopeks AS refunded,
           payment.disputed_at IS NOT NULL AS disputed,
           split_part(reward.external_id, ':', 3)::integer AS extra
    FROM transactions reward
    JOIN transactions payment ON payment.id = substring(reward.external_id FROM '^referral-promo:([0-9]+):')::integer
    WHERE reward.type = 'referral_reward' AND reward.is_completed
      AND reward.external_id ~ '^referral-promo:[0-9]+:[0-9]+$'
      AND payment.completed_at >= '2027-01-01' AND payment.completed_at < '2027-01-11'
), cohort AS (
    SELECT rewards.*,
           EXISTS (
               SELECT 1 FROM transactions t
               WHERE t.user_id = friend AND t.is_completed AND t.type = 'deposit'
                 AND t.payment_method NOT IN ('balance','manual')
                 AND t.disputed_at IS NULL AND t.amount_kopeks > t.refunded_kopeks
                 AND t.completed_at > paid_at AND t.completed_at < paid_at + interval '30 days'
                 AND t.id <> payment_id
           ) AS repeated
    FROM rewards
)
SELECT count(DISTINCT inviter) AS inviters, count(DISTINCT friend) AS friends,
       count(*) AS awards, coalesce(sum(gross), 0) / 100.0 AS first_payments_rub,
       coalesce(sum(extra), 0) / 100.0 AS scheduled_extra_rub,
       count(*) FILTER (WHERE disputed OR refunded > 0) AS disputed_or_refunded,
       count(*) FILTER (WHERE paid_at <= now() - interval '30 days') AS mature_30d,
       count(*) FILTER (WHERE paid_at <= now() - interval '30 days' AND repeated) AS paid_again_30d
FROM cohort;
ROLLBACK;
