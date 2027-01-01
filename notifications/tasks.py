from celery import shared_task


@shared_task(ignore_result=True)
def holiday_greetings():
    from .scheduled import dispatch
    return dispatch("holiday")


@shared_task(ignore_result=True)
def monthly_reviews():
    from .scheduled import dispatch
    return dispatch("monthly")
