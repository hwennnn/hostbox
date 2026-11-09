from hostbox.runtime.base import RuntimeUnavailable


def test_an_exec_that_was_never_sent_is_safe_to_retry(fake):
    fake.runtime.lose_every_instance()
    error = fake.refused(503, "host_unavailable", cmd="true")
    assert error["retryable"] is True
    assert "did not start" in error["message"]


def test_an_exec_that_fails_after_it_was_sent_may_have_run(fake, monkeypatch):
    sent = fake.runtime.exec

    async def lost_after_sending(instance_id, spec):
        handle = await sent(instance_id, spec)

        async def lost():
            raise RuntimeUnavailable("the reply was lost")

        handle.wait = lost
        return handle

    monkeypatch.setattr(fake.runtime, "exec", lost_after_sending)
    error = fake.refused(503, "host_unavailable", cmd="true")
    assert error["retryable"] is False
    assert "may have run" in error["message"]
