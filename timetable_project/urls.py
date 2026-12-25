"""
URL configuration for timetable_project project.
"""

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import path, include, re_path
from django.views.static import serve
from django.views.decorators.http import require_safe
from django.http import Http404
from pathlib import Path


@require_safe
def demo_media(request, path):
    # Only the file formats used by this classroom demo are served.
    if Path(path).suffix.lower() not in {'.pdf', '.jpg', '.jpeg', '.png', '.webp'}:
        raise Http404
    response = serve(request, path, document_root=settings.MEDIA_ROOT)
    response['X-Content-Type-Options'] = 'nosniff'
    response['Content-Security-Policy'] = "sandbox; default-src 'none'"
    return response

urlpatterns = [
    path('admin/', admin.site.urls),
    path('', include('timetable.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
else:
    urlpatterns += [re_path(r'^media/(?P<path>.+)$', demo_media)]

admin.site.site_header = '個人課表維護系統後台'
admin.site.site_title = '課表後台'
admin.site.index_title = '管理首頁'
